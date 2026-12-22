"""Backtest harness: replay recorded market data through the real MonitorLoop.

Runs the actual screening/confirmation/entry/exit machinery against a timeline
of snapshots and quotes using PaperBroker, and reports win rate and P&L. This
measures the strategy instead of guessing at it.

Timeline input is JSON:
{
  "steps": [
    {
      "time": "2026-10-07T04:45:00-04:00",
      "snapshots": [ {MarketSnapshot fields...} ],
      "quotes": [ {"symbol": "ABC", "bid": 1.0, "ask": 1.01, "last": 1.0,
                   "bid_volume": 50, "ask_volume": 100, "asof": "2026-10-07T04:45:00-04:00"} ],
      "confirmations": {"ABC": {"bullish": {"passed": true, "score": 0.8, "signals_present": 3,
                                           "asof": "2026-10-07T04:45:00-04:00"}}}
    }
  ]
}

Archived peak replays also feed the production peak exit: the replay brokers keep one-minute
bars per symbol and answer `recent_minute_bars(symbol, now)` with completed minutes only. Bars are built from the
price and cumulative volume of each step, or taken from an optional per-step "bars" list of
[symbol, minute, open, high, low, close, volume-or-null] rows that the recorded-data compactor precomputes.
"""

from __future__ import annotations

import json
import math
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from itertools import chain
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Callable, Iterable, Iterator

from .config import STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .bracket_research import Comparison
from .execution_evidence import (ENTRY_CHAIN_SECONDS, align_observations, entry_report_known, executable, fresh,
                                 observed_borrow, observed_quote, source_time)
from .monitor import FORCED_EXIT_TRIGGERS, LoopEvent, LoopSummary, MonitorLoop
from .decision_trace import DecisionTrace, audit_counts, compare
from .paper import OrderSide, OrderStatus, OrderType, PaperOrder, PaperBroker, Position, Quote
from .peak import PeakBar
from .peakstudies import STUDY_RULES, clean_peak_input, valid_bar
from .risk import MAX_ORDER_QUANTITY
from .rolling_reviews import summarize_rows
from .screen import MarketSnapshot, ProfiledCandidate
from .schedule import (EASTERN, OPENING_WINDOW, REDUCED_WINDOW, equity_order_session, extended_close, get_trading_session,
                       entry_window_open, fallback_entry, order_window_open, replay_calendar, scan_window_open, trading_period_day)
from .state import EquityPerformanceStore


@dataclass(frozen=True)
class BacktestTrade:
    symbol: str
    side: str
    quantity: int
    entry_price: Decimal
    exit_price: Decimal
    pnl: Decimal


@dataclass
class BacktestResult:
    total_trades: int = 0
    wins: int = 0
    losses: int = 0
    realized_pnl: Decimal = Decimal("0")
    trades: list[BacktestTrade] = field(default_factory=list)
    open_exposure: bool = False
    missing_signals: int = 0
    allocation_by_day: dict[str, dict] = field(default_factory=dict)
    rolling_reviews: dict = field(default_factory=dict)
    entry_signals: list[dict] = field(default_factory=list)
    learning_review: dict = field(default_factory=dict)
    quality_review: dict = field(default_factory=dict)
    bracket_research: dict = field(default_factory=dict)

    @property
    def win_rate(self) -> float:
        return self.wins / self.total_trades if self.total_trades else 0.0


def _snapshot_from(data: dict[str, Any], *, when: datetime | None = None) -> MarketSnapshot:
    from .selection_signals import validate, validate_reach
    from .topmovers import LIST_LIMIT, MOVER_RANK_RULES
    ranks_verified = data.get("mover_rank_rules") == MOVER_RANK_RULES
    if ranks_verified and any(rank is not None and (type(rank) is not int or not 1 <= rank <= LIST_LIMIT)
                              for rank in (data.get("gainer_rank"), data.get("loser_rank"))):
        raise ValueError("invalid observed mover rank")
    return validate_reach(validate(MarketSnapshot(
        symbol=str(data["symbol"]),
        discovery_sources=tuple(s for s in data.get("discovery_sources", []) if isinstance(s, str))
        if isinstance(data.get("discovery_sources"), list) else (),
        price=float(data["price"]),
        change_percent=float(data["change_percent"]),
        volume=int(data["volume"]),
        average_volume=int(data["average_volume"]),
        bid=float(data["bid"]),
        ask=float(data["ask"]),
        day_low=float(data["day_low"]),
        day_high=float(data["day_high"]),
        open_price=float(data["open_price"]) if data.get("open_price") is not None else None,
        previous_close=float(data["previous_close"]) if data.get("previous_close") is not None else None,
        overnight_price=float(data["overnight_price"]) if data.get("overnight_price") is not None else None,
        overnight_change_ratio=float(data["overnight_change_ratio"]) if data.get("overnight_change_ratio") is not None else None,
        overnight_volume=float(data["overnight_volume"]) if data.get("overnight_volume") is not None else None,
        extended_price=float(data["extended_price"]) if data.get("extended_price") is not None else None,
        extended_change_ratio=float(data["extended_change_ratio"]) if data.get("extended_change_ratio") is not None else None,
        extended_volume=float(data["extended_volume"]) if data.get("extended_volume") is not None else None,
        live_quote_available=data.get("live_quote_available", True) is True,
        gainer_rank=data.get("gainer_rank") if ranks_verified else None,
        loser_rank=data.get("loser_rank") if ranks_verified else None,
        same_time_relative_volume=_optional_number(data.get("same_time_relative_volume")),
        market_relative_strength=_optional_number(data.get("market_relative_strength")),
        benchmark_return_pct=_optional_number(data.get("benchmark_return_pct")),
        premarket_high_rejected=data.get("premarket_high_rejected"),
        premarket_low_rejected=data.get("premarket_low_rejected"),
        selection_history_days=data.get("selection_history_days", 0),
        selection_asof=data.get("selection_asof"),
        selection_rules=data.get("selection_rules"),
        mover_rank_rules=MOVER_RANK_RULES if ranks_verified else None,
        prior_session_range=_optional_number(data.get("prior_session_range")),
        premarket_range=_optional_number(data.get("premarket_range")),
        reach_asof=data.get("reach_asof"),
        reach_rules=data.get("reach_rules"),
    ), when), when)


def _optional_number(value: Any) -> float | None:
    if value is None:
        return None
    if type(value) not in (int, float):
        raise ValueError("invalid recorded number")
    return float(value)


def research_strategy(config: BotConfig) -> BotConfig:
    """Keep explicitly requested archived peak studies; pin the current opening bracket policy."""
    return config if config.daily_peak_mode and not config.timed_trailing_mode else regular_session_strategy(config)


def _quote_from(data: dict[str, Any]) -> Quote:
    quote = Quote(
        str(data["symbol"]).upper(),
        Decimal(str(data["bid"])),
        Decimal(str(data["ask"])),
        Decimal(str(data["last"])),
        Decimal(str(data["bid_volume"])) if data.get("bid_volume") is not None else None,
        Decimal(str(data["ask_volume"])) if data.get("ask_volume") is not None else None,
        asof=source_time(data.get("asof")),
        reference_price_basis=data.get("reference_price_basis", "observed_trade"),
    )
    if not all(value.is_finite() and value > 0 for value in (quote.bid, quote.ask, quote.last)) or quote.ask < quote.bid:
        raise ValueError(f"invalid observed quote for {quote.symbol}")
    return quote


def load_timeline(path: str | Path) -> list[dict[str, Any]]:
    """Load a backtest timeline from JSON ({"steps": [...]}) or recorded JSONL."""
    text = Path(path).read_text(encoding="utf-8")
    try:
        payload = json.loads(text)
        if isinstance(payload, list):
            steps = payload
        elif isinstance(payload, dict) and "time" in payload:
            steps = [payload]
        else:
            steps = payload.get("steps", []) if isinstance(payload, dict) else []
    except json.JSONDecodeError:
        # Recorded day files are JSONL: one step object per line.
        steps = [json.loads(line) for line in text.splitlines() if line.strip()]
    if not isinstance(steps, list):
        raise ValueError("timeline must contain a 'steps' list")
    return steps


def merge_observations(steps: Iterable[dict[str, Any]], *, now: datetime | None = None) -> list[dict[str, Any]]:
    """Unite simultaneous records and align still-fresh observed depth/borrow to later polls."""
    grouped: dict[datetime, dict[str, Any]] = {}
    for step in steps:
        stamp = datetime.fromisoformat(str(step["time"]))
        if stamp.tzinfo is None or (now is not None and stamp > now):
            raise ValueError("naive or future historical timestamp")
        merged = grouped.setdefault(stamp, {"time": stamp.isoformat(), "snapshots": [], "quotes": [],
                                            "confirmations": {}, "shortable": {}, "borrow": {}, "overnight": {},
                                            "corporate_actions": [], "halted": []})
        for name in ("snapshots", "quotes"):
            by_symbol = {item["symbol"]: item for item in merged[name]}
            for item in step.get(name, []):
                symbol = item["symbol"]
                previous = by_symbol.get(symbol)
                if previous is not None and previous != item:
                    if name != "quotes":
                        raise ValueError(f"conflicting snapshots for {symbol} at {stamp}")
                    old, new = observed_quote(previous, stamp), observed_quote(item, stamp)
                    if old is not None and new is not None:
                        if old.asof == new.asof and old != new:
                            raise ValueError(f"conflicting observed depth for {symbol} at {stamp}")
                        if old.asof > new.asof:
                            continue
                    elif old is not None:
                        continue
                by_symbol[symbol] = item
            merged[name] = list(by_symbol.values())
        for symbol, reports in step.get("confirmations", {}).items():
            merged["confirmations"].setdefault(symbol, {}).update(reports)
        if step.get("invalid_entry_snapshots"):
            merged["invalid_entry_snapshots"] = max(merged.get("invalid_entry_snapshots", 0), step["invalid_entry_snapshots"])
        for symbol, raw in step.get("peak_inputs", {}).items():
            peak = clean_peak_input(raw, stamp.timestamp())
            if peak is None:
                raise ValueError(f"invalid peak observation for {symbol} at {stamp}")
            inputs = merged.setdefault("peak_inputs", {})
            prior = inputs.get(symbol, {})
            if any(prior[key] != peak[key] for key in prior.keys() & peak.keys()):
                raise ValueError(f"conflicting peak observations for {symbol} at {stamp}")
            inputs[symbol] = {**prior, **peak}
        if "bars" in step:
            compact = {(row[0], row[1]): row for row in merged.get("bars", [])}
            for row in step["bars"]:
                if (not isinstance(row, list) or len(row) != 7 or not isinstance(row[0], str) or not row[0]
                        or not valid_bar(row[1:], stamp.timestamp(), unknown_volume=True)):
                    raise ValueError(f"invalid compact minute bar at {stamp}")
                if compact.setdefault((row[0], row[1]), row) != row:
                    raise ValueError(f"conflicting compact minute bars for {row[0]} at {stamp}")
            merged["bars"] = [compact[key] for key in sorted(compact)]
        merged["shortable"].update(step.get("shortable", {}))
        for symbol, row in step.get("borrow", {}).items():
            if symbol in merged["borrow"] and merged["borrow"][symbol] != row:
                raise ValueError(f"conflicting borrow observations for {symbol} at {stamp}")
            merged["borrow"][symbol] = row
        merged["overnight"].update(step.get("overnight", {}))
        merged["halted"] = sorted(set(merged["halted"]) | set(step.get("halted", [])))
        for action in step.get("corporate_actions", []):
            if action not in merged["corporate_actions"]:
                merged["corporate_actions"].append(action)
    ordered = [grouped[stamp] for stamp in sorted(grouped)]
    align_observations(ordered)
    return ordered


def _tally(trades: Iterable[dict[str, Any]], result: BacktestResult) -> BacktestResult:
    for trade in trades:
        pnl = Decimal(trade["realized_pnl_usd"])
        result.trades.append(BacktestTrade(trade["symbol"], trade["direction"], trade["entry_quantity"],
                                           Decimal(trade["entry_average_price"]), Decimal(trade["exit_average_price"]), pnl))
        result.total_trades += 1
        result.realized_pnl += pnl
        result.wins += int(pnl > 0)
        result.losses += int(pnl < 0)
    return result


def run_backtest(
    timeline: list[dict[str, Any]],
    config: BotConfig | None = None,
    *,
    starting_cash: float = 100_000,
    confirmation: Callable[[str], Any] | None = None,
    allow_shorts: bool | None = None,
) -> BacktestResult:
    """Replay a timeline through the real MonitorLoop with a PaperBroker.

    The default regular-session replay requires recorded depth, borrow for shorts,
    and reports for confirmation checks. A caller can explicitly select a
    legacy non-peak config for the original simplified PaperBroker study.
    """
    if config is None or config.timed_trailing_mode:
        config = regular_session_strategy(config or BotConfig())
    result = BacktestResult()
    if not timeline:
        if config.timed_trailing_mode:
            result.rolling_reviews = summarize_rows([], fee_per_share=Decimal(0))
        return result
    # A standalone replay must work from a read-only release. Keep its
    # disposable ledger in the process's private temporary area.
    with TemporaryDirectory(prefix="tradebot-backtest-") as directory:
        if config.daily_peak_mode:
            recorded = config.timed_trailing_mode and any("selection_checks" in row for row in timeline)
            if recorded:
                from .recorded_history import decision_timeline
                observations = decision_timeline(timeline)
            else:
                observations = merge_observations(timeline)
            metrics = _run_observed_replay(observations, config, Path(directory),
                                           ExecutionStress(slippage_bps=0, fee_per_share=0),
                                           starting_cash=starting_cash, confirmation_override=confirmation,
                                           recorded=recorded, allow_shorts=config.allow_shorts if allow_shorts is None else allow_shorts)
            if metrics["errors"]:
                raise RuntimeError(f"backtest encountered {metrics['errors']} poll errors")
            result.open_exposure, result.missing_signals = metrics["open_exposure"], metrics["missing_signals"]
            result.allocation_by_day = metrics["allocation_by_day"]
            result.rolling_reviews = metrics.get("rolling_reviews", {})
            result.entry_signals = metrics.get("entry_signals", [])
            result.learning_review = metrics.get("learning_review", {})
            result.quality_review = metrics.get("quality_review", {})
            result.bracket_research = metrics.get("bracket_research", {})
            return _tally(json.loads((Path(directory) / "execution.json").read_text(encoding="utf-8"))["trades"], result)
        broker = _ReplayBroker(starting_cash)
        broker.now = datetime.fromisoformat(str(timeline[0]["time"]))
        ledger = EquityPerformanceStore(Path(directory) / "execution.json", "offline")
        managed = config.full_account_allocation or config.trade_review_enabled
        loop = MonitorLoop(broker, config, confirmation=confirmation, now_provider=lambda: broker.now,
                           allow_entries=True, allow_shorts=allow_shorts, performance_store=ledger if managed else None)
        for step in timeline:
            broker.now = datetime.fromisoformat(str(step["time"]))
            snapshots = [_snapshot_from(raw, when=broker.now) for raw in step.get("snapshots", [])]
            loop.snapshot_provider = lambda: snapshots
            for raw in step.get("quotes", []):
                fills = broker.process_quote(_quote_from(raw))
                if not managed:  # Legacy study tallies executions without applying review gates.
                    for order in fills:
                        role = "ENTRY" if order.order_id in loop._entry_order_ids else "EXIT"
                        ledger.record_fill(order, role, broker.now)
            if not managed:
                ledger.finalize(broker.get_positions(), broker.now, config, loop.min_confirmation_score)
            summary = loop.run_once()
            for event in summary.events:
                if event.kind == "error":
                    raise RuntimeError(f"backtest poll failed at {step['time']}: {event.detail}")
        return _tally(ledger.data["trades"], result)


__all__ = ["BacktestResult", "BacktestTrade", "load_timeline", "run_backtest"]


@dataclass(frozen=True)
class ExecutionStress:
    spread_multiplier: float = 1.0
    slippage_bps: float = 2.0
    fee_per_share: float = 0.005
    partial_fraction: float = 1.0
    reject_every: int = 0
    outage_every: int = 0
    disable_borrow: bool = False
    borrow_daily_bps: float = 1.0
    # Overnight (20:00-04:00) books are thinner: extra spread and partial fills.
    night_spread_multiplier: float = 1.0
    night_partial_fraction: float = 1.0
    # Applies while entries may be placed: thin-book stress.
    entry_spread_multiplier: float = 1.0
    entry_partial_fraction: float = 1.0
    reject_stops: bool = False
    # Webull refuses the take-profit/stop-loss position bracket: protection degrades to a plain stop.
    reject_brackets: bool = False
    throttle_brackets: int = 0
    share_limit: int = MAX_ORDER_QUANTITY
    capital_multiplier: int = 1


VOLUME_WINDOW = 13  # the peak detector's volume read looks at this many recent bars


class MinuteTape:
    """One symbol's completed one-minute bars, built from price and cumulative-day-volume observations.

    A bar's volume is the sum of the cumulative-volume increases seen in its minute, so observations without a
    volume (quote-only polls) make price-only bars. Minutes with observed volume but no trades are dropped, like
    the live feed. Only completed minutes are ever returned.
    """

    __slots__ = ("bars", "known", "_open", "_volume")

    def __init__(self, capacity: int = 480) -> None:
        self.bars: deque[PeakBar] = deque(maxlen=capacity)
        self.known: deque[bool] = deque(maxlen=capacity)
        self._open: list[Any] | None = None  # [minute, open, high, low, close, volume, volume_known]
        self._volume: float | None = None

    def observe(self, stamp: float, price: float, volume: float | None = None) -> None:
        if not (math.isfinite(price) and price > 0):
            return
        minute = int(stamp // 60)
        delta = None
        if volume is not None and math.isfinite(volume) and volume >= 0:
            if self._volume is not None and volume >= self._volume:
                delta = volume - self._volume  # a lower cumulative volume is a feed reset: no delta
            self._volume = volume
        bar = self._open
        if bar is not None and minute < bar[0]:
            return
        if bar is None or minute > bar[0]:
            self.settle(minute)
            bar = self._open = [minute, price, price, price, price, 0.0, False]
        else:
            bar[2] = max(bar[2], price)
            bar[3] = min(bar[3], price)
            bar[4] = price
        if delta is not None:
            bar[5] += delta
            bar[6] = True

    def settle(self, before: int) -> None:
        """Complete the open bar once its minute is earlier than minute `before`."""
        bar = self._open
        if bar is not None and bar[0] < before:
            self._open = None
            if not bar[6] or bar[5] > 0:
                self.bars.append(PeakBar(bar[0], bar[1], bar[2], bar[3], bar[4], bar[5]))
                self.known.append(bar[6])

    def add(self, bar: PeakBar, known: bool) -> None:
        """Append an already completed bar (from a precomputed day); older or repeated minutes are ignored."""
        if not self.bars or bar.minute > self.bars[-1].minute:
            self.bars.append(bar)
            self.known.append(known)

    def drain(self, after: int, before: int) -> list[tuple[PeakBar, bool]]:
        """Completed bars with after < minute < before, oldest first, with their volume-known flags."""
        self.settle(before)
        found: list[tuple[PeakBar, bool]] = []
        for bar, known in zip(reversed(self.bars), reversed(self.known)):
            if bar.minute <= after:
                break
            if bar.minute < before:
                found.append((bar, known))
        found.reverse()
        return found

    def completed(self, now_minute: int) -> list[PeakBar] | None:
        self.settle(now_minute)
        pairs = [(bar, known) for bar, known in zip(self.bars, self.known) if bar.minute < now_minute]
        if not pairs:
            return None
        if all(known for _, known in pairs[-VOLUME_WINDOW:]):
            return [bar for bar, _ in pairs]
        # Real and missing volumes must not mix in the detector's volume baseline: fall back to price only.
        return [replace(bar, volume=0.0) if bar.volume else bar for bar, _ in pairs]


class _ReplayBroker(PaperBroker):
    """Paper buying power and DAY order expiry on the simulated exchange clock."""

    def __init__(self, starting_cash: float) -> None:
        super().__init__(starting_cash)
        self._now: datetime | None = None
        self._expirations: dict[int, datetime] = {}
        self.quote_times: dict[str, datetime] = {}
        self._tapes: dict[str, MinuteTape] = {}
        self.peak_inputs: dict[str, dict[str, Any]] = {}

    @property
    def now(self) -> datetime:
        if self._now is None:
            raise ValueError("set a replay timestamp before using the broker")
        return self._now

    @now.setter
    def now(self, when: datetime) -> None:
        if when.tzinfo is None or (self._now is not None and when < self._now):
            raise ValueError("replay timestamps must be timezone-aware and chronological")
        self._now = when.astimezone(EASTERN)
        for order_id, expiry in list(self._expirations.items()):
            if self.now >= expiry:
                self.cancel_order(order_id)
            if self.orders[order_id].status is not OrderStatus.OPEN:
                del self._expirations[order_id]

    def _refuse_duplicate(self, details: tuple) -> None:
        if any(order.status is OrderStatus.OPEN and details == (
            order.symbol, order.side, order.quantity, order.order_type, order.limit_price, order.stop_price,
            order.trading_session, order.time_in_force,
        ) for order in self.orders.values()):
            # Webull refuses a second working order whose details match an existing one exactly.
            raise RuntimeError("OPENAPI_SIM_REJECTION: Duplicate Order. You already have an existing order "
                               "with the exact same order details.")

    def submit_order(self, symbol: str, side: OrderSide, quantity: int, order_type: OrderType,
                     *, trading_session: str = "CORE", **kwargs: Any) -> PaperOrder:
        session = equity_order_session(self.now)
        dormant_stop = order_type is OrderType.STOP and trading_session == "CORE"
        if session == "CLOSED" or trading_session not in ("CORE", "ALL", "NIGHT") or (
            trading_session == "CORE" and session != "CORE" and not dormant_stop
        ) or (not dormant_stop and (trading_session == "NIGHT") != (session == "NIGHT")):
            raise RuntimeError("OPENAPI_SIM_REJECTION: unsupported execution session")
        if order_type is OrderType.STOP and trading_session != "CORE":
            raise RuntimeError("OPENAPI_SIM_REJECTION: stops require CORE")
        if trading_session == "NIGHT" and order_type is not OrderType.LIMIT:
            raise RuntimeError("OPENAPI_SIM_REJECTION: overnight orders must be limit orders")
        details = (symbol.upper(), side, quantity, order_type, self._decimal_or_none(kwargs.get("limit_price")),
                   self._decimal_or_none(kwargs.get("stop_price")), trading_session,
                   kwargs.get("time_in_force", "DAY"))
        self._refuse_duplicate(details)
        order = super().submit_order(symbol, side, quantity, order_type, trading_session=trading_session, **kwargs)
        if order.time_in_force == "GTC":
            return order
        if trading_session == "NIGHT":
            # Overnight DAY orders expire when the overnight session ends at 04:00.
            expiry = datetime.combine(trading_period_day(self.now) + timedelta(days=1), time(4), EASTERN)
        else:
            day = get_trading_session(self.now.date())
            expiry = (day.market_close if trading_session == "CORE" else
                      datetime.combine(day.session_date, extended_close(day), EASTERN))
        self._expirations[order.order_id] = expiry
        return order

    def _fill_price(self, order: PaperOrder, quote: Quote) -> Decimal | None:
        if order.trading_session == "CORE" and equity_order_session(self.now) != "CORE":
            return None
        return super()._fill_price(order, quote)

    def get_latest_quote(self, symbol: str) -> Quote | None:
        return super().get_latest_quote(symbol) if fresh(self.quote_times.get(symbol.upper()), self.now, 30) else None

    def process_quote(self, quote: Quote) -> list[PaperOrder]:
        # In the legacy paper study the timeline clock is the observation clock.
        when = quote.asof if quote.asof is not None else self.now
        if not fresh(source_time(when), self.now, 30):
            return []
        self.quote_times[quote.symbol.upper()] = when
        return super().process_quote(quote)

    def get_buying_power(self) -> Decimal:
        short_commitment = sum((abs(position.quantity) * position.average_price * 2
                                for position in self.positions.values() if position.quantity < 0), Decimal("0"))
        return max(Decimal("0"), self.cash - short_commitment)

    def observe_trade(self, symbol: str, when: datetime, price: float, volume: float | None = None) -> None:
        """Feed one observed price (and cumulative day volume) into the symbol's minute bars."""
        key = symbol.upper()
        tape = self._tapes.get(key)
        if tape is None:
            tape = self._tapes[key] = MinuteTape()
        tape.observe(when.timestamp(), price, volume)

    def load_minute_bar(self, symbol: str, bar: PeakBar, known: bool = True) -> None:
        key = symbol.upper()
        tape = self._tapes.get(key)
        if tape is None:
            tape = self._tapes[key] = MinuteTape()
        tape.add(bar, known)

    def recent_minute_bars(self, symbol: str, now: datetime) -> list[PeakBar] | None:
        """Completed minutes strictly before `now`'s minute, oldest first; None until a minute has completed."""
        observed = self.peak_inputs.get(symbol.upper())
        if observed is not None:
            if not 0 <= now.timestamp() - observed["asof"] <= 90:
                return None
            return [PeakBar(*row) for row in observed.get("bars", []) if row[0] < int(now.timestamp() // 60)]
        tape = self._tapes.get(symbol.upper())
        return None if tape is None else tape.completed(int(now.timestamp() // 60))


class ResearchBroker(_ReplayBroker):
    opening_only = False

    def __init__(self, starting_cash: float, stress: ExecutionStress) -> None:
        super().__init__(starting_cash)
        self.stress = stress
        self.shortable: set[str] = set()
        self.short_outcomes: dict[str, list[tuple[datetime, int]]] = {}
        self._short_fill_caps: dict[int, list[tuple[datetime, int]]] = {}
        self._covers: set[int] = set()
        self.halted: set[str] = set()
        self._processed_books: dict[str, datetime] = {}
        self._remaining_depth: dict[str, dict[bool, int]] = {}
        self.costs = Decimal("0")
        self.order_attempts = 0
        self.rejected_sizes: dict[str, int] = {}
        self.share_limit_rejections = 0
        self.protection_throttles = 0
        self.max_entry_request = 0
        self.extended_entries = 0
        self.reduced_entry: Callable[[str, OrderSide], bool] | None = None
        self.fill_events = 0
        self.outage = False
        self.settling = False  # recorded days end at the last decision quote: see _settle_recorded_end
        self._entry_cutoffs: dict[int, datetime] = {}
        self._submitted_at: dict[int, datetime] = {}
        # Keep rejected and unfilled attempts alongside the later allocation
        # orders. Retain terminal status even after the daily broker reset.
        self.first_entries: dict[str, dict] = {}
        self.allocation_by_day: dict[str, dict] = {}
        self._entry_samples: dict[int, tuple[dict, PaperOrder]] = {}
        self.bracket_comparison: Comparison | None = None
        self.entry_fallback = False
        self.residual_entry = False
        self.entry_plan: int | None = None
        self.entry_book: Quote | None = None
        self.requests_above_displayed = 0

    def allocation_day(self, day: str) -> dict:
        return self.allocation_by_day.setdefault(day, dict(attempts=[], truncated=False, audit=audit_counts()))

    def finish_entry_samples(self) -> None:
        for sample, order in self._entry_samples.values():
            if order.status is OrderStatus.CANCELED:
                sample["event"] = "canceled"

    def get_latest_quote(self, symbol: str) -> Quote | None:
        if self.outage or symbol in self.halted:
            return None
        return super().get_latest_quote(symbol)

    def replace_stop_order(self, order_id: int, stop_price: Decimal) -> PaperOrder:
        self.order_attempts += 1
        if self.stress.reject_stops or (self.stress.reject_every and self.order_attempts % self.stress.reject_every == 0):
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled stop modification rejection")
        return super().replace_stop_order(order_id, stop_price)

    def submit_order(self, symbol: str, side: OrderSide, quantity: int, order_type: OrderType,
                     *, trading_session: str = "CORE", **kwargs: Any) -> PaperOrder:
        self.order_attempts += 1
        position = self.get_position(symbol)
        entry = side is OrderSide.SHORT or (side is OrderSide.BUY and (not position or position.quantity >= 0))
        if entry:
            self.max_entry_request = max(self.max_entry_request, quantity)
        sample = None
        if entry and self._now is not None:
            day = self.now.astimezone(EASTERN).date().isoformat()
            campaign = self.allocation_day(day)
            book = self.entry_book
            depth = (book.bid_volume if side is OrderSide.SHORT else book.ask_volume) if (
                book is not None and book.symbol == symbol) else None
            displayed = int(depth) if depth is not None and depth.is_finite() else None
            if displayed is not None and quantity > displayed:
                self.requests_above_displayed += 1
                campaign["requests_above_displayed"] = campaign.get("requests_above_displayed", 0) + 1
            # Bound the volume of diagnostic data stored in every replay cache
            # and stress report. A truncated sequence cannot pass calibration.
            if len(campaign["attempts"]) >= 64:
                campaign["truncated"] = True
            else:
                sample = dict(
                    at=self.now.isoformat(), symbol=symbol, side=side.value, quantity=quantity,
                    fallback=self.entry_fallback, residual=self.residual_entry, event="rejected", filled_quantity=0)
                if self.entry_plan is not None:
                    sample["planned_quantity"] = self.entry_plan
                if displayed is not None:
                    sample["displayed"] = displayed
                campaign["attempts"].append(sample)
                self.first_entries.setdefault(day, sample)
        refused = self.rejected_sizes.get(f"{symbol}:{side.value}") if entry else None
        if quantity > min(self.stress.share_limit, MAX_ORDER_QUANTITY) or (refused is not None and quantity >= refused):
            if sample is not None:
                sample["size_rejection"] = ("recorded" if refused is not None and quantity >= refused else "stress")
            self.share_limit_rejections += 1
            raise RuntimeError("OPENAPI_SIM_REJECTION: OPENAPI_ORDER_RISK_RULE_SHARES")
        if order_type is OrderType.STOP and self.stress.reject_stops:
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled stop rejection")
        if side is OrderSide.SHORT and (self.stress.disable_borrow or
                                       (symbol not in self.shortable and symbol not in self.short_outcomes)):
            raise RuntimeError("OPENAPI_SIM_REJECTION: historical borrow unavailable")
        if trading_session == "NIGHT":
            # Webull overnight: buy-side only (shorts 417), eligible instruments only.
            if side is OrderSide.SHORT:
                raise RuntimeError("OPENAPI_SIM_REJECTION: invalid support_trading_session, value: NIGHT")
            if symbol not in self.overnight_symbols:
                raise RuntimeError("OPENAPI_SIM_REJECTION: instrument not eligible for overnight trading")
        if trading_session != "CORE" and order_type is not OrderType.LIMIT:
            raise RuntimeError("OPENAPI_SIM_REJECTION: outside-hours market order")
        if self.stress.reject_every and self.order_attempts % self.stress.reject_every == 0 and not self.settling:
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled rejection")
        order = super().submit_order(symbol, side, quantity, order_type, trading_session=trading_session, **kwargs)
        self._submitted_at[order.order_id] = self.now
        if sample is not None:
            sample.update(event="accepted", order_id=order.order_id)
            self._entry_samples[order.order_id] = sample, order
        if not entry and side is OrderSide.BUY:
            self._covers.add(order.order_id)
        if side is OrderSide.SHORT and symbol in self.short_outcomes:
            self._short_fill_caps[order.order_id] = self.short_outcomes.pop(symbol)
        if entry and order_window_open(self.now):
            # A sparse tape must not fill a resting entry with a post-window quote.
            session = get_trading_session(self.now.date())
            assert session is not None
            if self.opening_only and not fallback_entry(self.now):
                reduced = self.reduced_entry is not None and self.reduced_entry(symbol, side)
                cutoff = session.market_open + (REDUCED_WINDOW if reduced else OPENING_WINDOW)
                self.extended_entries += int(self.now >= session.market_open + OPENING_WINDOW)
            else:
                cutoff = session.exit_time
            self._entry_cutoffs[order.order_id] = cutoff
        order.client_order_id = kwargs.get("client_order_id") or f"simulation-{order.order_id}"
        return order

    def submit_position_bracket(self, symbol: str, side: OrderSide, quantity: int, *, take_profit: Decimal,
                                stop_loss: Decimal, take_profit_id: str | None = None, stop_loss_id: str | None = None,
                                combo_id: str | None = None) -> tuple[PaperOrder, PaperOrder]:
        self.order_attempts += 1
        if quantity > min(self.stress.share_limit, MAX_ORDER_QUANTITY):
            self.share_limit_rejections += 1
            raise RuntimeError("OPENAPI_SIM_REJECTION: OPENAPI_ORDER_RISK_RULE_SHARES")
        if self.protection_throttles < self.stress.throttle_brackets:
            self.protection_throttles += 1
            raise RuntimeError("HTTP 429, Code: TOO_MANY_REQUESTS")
        if self.stress.reject_brackets or self.stress.reject_stops:
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled position bracket rejection")
        if self.stress.reject_every and self.order_attempts % self.stress.reject_every == 0 and not self.settling:
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled rejection")
        self._check_position_bracket(symbol, side, quantity, take_profit, stop_loss)
        if equity_order_session(self.now) != "CORE":
            raise RuntimeError("OPENAPI_SIM_REJECTION: unsupported execution session")
        # Webull places both legs in one request: neither is placed when either would be a duplicate.
        for order_type, limit, stop in ((OrderType.LIMIT, take_profit, None), (OrderType.STOP, None, stop_loss)):
            self._refuse_duplicate((symbol.upper(), side, quantity, order_type,
                                    self._decimal_or_none(None if limit is None else float(limit)),
                                    self._decimal_or_none(None if stop is None else float(stop)), "CORE", "GTC"))

        def leg(*args: Any, **kwargs: Any) -> PaperOrder:
            order = _ReplayBroker.submit_order(self, *args, **kwargs)
            self._submitted_at[order.order_id] = self.now
            order.client_order_id = kwargs.get("client_order_id") or f"simulation-{order.order_id}"
            return order

        return self._bracket_legs(symbol, side, quantity, take_profit, stop_loss, take_profit_id, stop_loss_id,
                                  combo_id, submit=leg)

    def process_quote(self, quote: Quote) -> list[PaperOrder]:
        if not self.outage:
            for order_id, cutoff in list(self._entry_cutoffs.items()):
                if self.now >= cutoff:
                    self.cancel_order(order_id)
                    del self._entry_cutoffs[order_id]
        if not executable(quote, self.now):
            self.quote_times.pop(quote.symbol, None)
            return []
        assert quote.asof is not None
        previous = self._processed_books.get(quote.symbol)
        final_book = self.settling and self.opening_only
        if previous is not None and quote.asof <= previous and not final_book:
            return []  # a cached book isn't another opportunity to fill at the same depth
        self.last_quotes[quote.symbol] = quote
        self._processed_books[quote.symbol] = self.quote_times[quote.symbol] = quote.asof
        session = equity_order_session(self.now)
        if quote.symbol in self.halted or session == "CLOSED":
            return []
        if session == "NIGHT" and quote.symbol not in self.overnight_symbols:
            return []
        partial = self.stress.partial_fraction * (self.stress.night_partial_fraction if session == "NIGHT" else 1.0)
        filled = []
        assert quote.ask_volume is not None and quote.bid_volume is not None
        depth_left = {True: int(quote.ask_volume), False: int(quote.bid_volume)}
        if final_book:
            depth_left = self._remaining_depth.get(quote.symbol, {True: 0, False: 0})
        elif self.settling:
            partial, depth_left = 1.0, {True: 10 ** 12, False: 10 ** 12}
        else:
            self._remaining_depth[quote.symbol] = depth_left
        for order in list(self.orders.values()):
            if order.status is not OrderStatus.OPEN or order.symbol != quote.symbol:
                continue
            if final_book and (order.order_type is not OrderType.MARKET or order.order_id in self._entry_cutoffs):
                continue  # only the exit can cross the residual book, never a new entry or a bracket leg
            if not final_book and quote.asof < self._submitted_at[order.order_id]:
                continue
            if order.side is OrderSide.SHORT and (self.stress.disable_borrow or
                    (order.symbol not in self.shortable and order.order_id not in self._short_fill_caps)):
                self.cancel_order(order.order_id)
                continue
            price = self._fill_price(order, quote)
            if price is None:
                continue
            sign = 1 if order.side is OrderSide.BUY else -1
            price *= 1 + Decimal(str(self.stress.slippage_bps)) / 10000 * sign
            if order.limit_price is not None and ((order.side is OrderSide.BUY and price > order.limit_price) or (order.side is not OrderSide.BUY and price < order.limit_price)):
                continue
            remaining = order.quantity - order.filled_quantity
            buy = order.side is OrderSide.BUY
            if not depth_left[buy]:
                continue
            fraction = partial
            if not self.settling and order.order_id in self._entry_cutoffs:
                fraction *= self.stress.entry_partial_fraction
            quantity = min(remaining, max(1, int(remaining * fraction)), depth_left[buy])
            if order.order_id in self._short_fill_caps:
                # An actual short fill proves borrow only up to the quantity confirmed by this book.
                fills = self._short_fill_caps[order.order_id]
                cap = next((n for at, n in reversed(fills) if at <= quote.asof), 0)
                quantity = min(quantity, cap - order.filled_quantity)
                if quantity < 1:
                    if cap == fills[-1][1]:
                        self.cancel_order(order.order_id)
                    continue
            fee_per_share = Decimal(str(self.stress.fee_per_share))
            position = self.get_position(quote.symbol)
            cover = order.side is OrderSide.BUY and (order.leg or order.time_in_force == "GTC"
                                                     or order.order_id in self._covers)
            if order.side is OrderSide.SHORT or (order.side is OrderSide.BUY and not cover):
                affordable = int(self.get_buying_power() / (price + fee_per_share))
                quantity = min(quantity, affordable)
                if quantity < 1:
                    self.cancel_order(order.order_id)
            else:
                # A closing order never sells or covers more than is held (another exit may have filled first).
                held = 0 if position is None else (position.quantity if order.side is OrderSide.SELL
                                                   else -position.quantity)
                quantity = min(quantity, max(0, held))
                if quantity < 1:
                    self.cancel_order(order.order_id)
            if quantity < 1:
                continue
            depth_left[buy] -= quantity
            clone = replace(order, quantity=quantity, filled_quantity=0, status=OrderStatus.OPEN)
            self._apply_fill(clone, price)
            notional = (order.fill_price or Decimal("0")) * order.filled_quantity + price * quantity
            order.filled_quantity += quantity
            order.fill_price = notional / order.filled_quantity
            order.status = OrderStatus.FILLED if order.filled_quantity == order.quantity else OrderStatus.OPEN
            if order.order_id in self._entry_samples:
                sample, _ = self._entry_samples[order.order_id]
                if self.bracket_comparison is not None:
                    self.bracket_comparison.fill(self.now, order.symbol, "short" if order.side is OrderSide.SHORT else "long",
                                                 "fallback" if sample["fallback"] else "main", quantity, price)
                sample.setdefault("first_fill", self.now.isoformat())
                sample.setdefault("partial", order.filled_quantity < order.quantity)
                sample.update(filled_quantity=order.filled_quantity, fill_price=float(order.fill_price),
                              event="filled" if order.status == OrderStatus.FILLED else "partial")
            self._settle_combo(order)
            fee = fee_per_share * quantity
            self.cash -= fee
            self.costs += fee
            self.fill_events += 1
            filled.append(order)
        return filled


class _MissingEntryReport(Exception):
    pass


class _ReplayLedger(EquityPerformanceStore):
    """Write the final audit once. These disposable simulations are never resumed mid-window."""

    def save(self) -> None:
        pass

    def flush(self) -> None:
        super().save()


def _same_roster_chain(observed: datetime, decision: datetime) -> bool:
    """A grouped comparison cannot span a session change or extend an old discovery roster."""
    return (fresh(observed, decision, ENTRY_CHAIN_SECONDS)
            and observed.astimezone(EASTERN).date() == decision.astimezone(EASTERN).date()
            and equity_order_session(observed) == equity_order_session(decision))


class _RecordedMonitor(MonitorLoop):
    observed_confirmation: Callable[[str, str], Any]
    observed_borrow_required = False
    known_borrow: dict[str, bool] = {}
    borrow_gaps = 0
    selection_checks: dict[str, str] | None = None
    allocation_check = False
    decision_poll = True
    recorded_decisions = False
    trend_gaps = 0
    roster_observed_at: datetime | None = None
    trace: DecisionTrace | None = None

    def _stage_quote(self, symbol, stage, cohort_quote):
        if self.trace is not None:
            result = self.trace.take(stage, symbol, self._now())
        else:
            result = super()._stage_quote(symbol, stage, cohort_quote)
        # Keep each retry's actual submission book, including refused attempts.
        if stage == "submit":
            self.broker.entry_book = result[0]
        return result

    def _snapshot_time(self) -> datetime:
        return self.roster_observed_at or self._now()

    def _symbol_trend(self, symbol: str) -> str | None:
        if self.selection_checks is None:
            return None
        # A recorded check is single-use. Legacy timelines without a trace
        # remain diagnostic only and cannot supply promotion evidence.
        trend = (self.selection_checks.pop(symbol, None) if self.trace is not None
                 else self.selection_checks.get(symbol))
        recheck = self.selection_checks.pop(f"{symbol}:recheck", None)
        if recheck is not None:
            self.selection_checks[symbol] = recheck
        if trend in ("unknown", "no_book"):
            return None
        if trend not in ("up", "down"):
            self.trend_gaps += 1
            raise _MissingEntryReport()
        return trend

    def _maybe_enter(self, summary: LoopSummary) -> None:
        if not self.decision_poll:
            return
        try:
            super()._maybe_enter(summary)
        except _MissingEntryReport:
            # The prepared pick also needs a fresh opening trend, outside _select_candidate.
            self._opening_pick = None

    def _maybe_allocate(self, positions: dict[str, Position], summary: LoopSummary) -> None:
        campaign = self.performance_store.data.get("allocation") if self.performance_store else None
        if (campaign and self.recorded_decisions and not self.allocation_check
                and self._entry_order_open(campaign["symbol"], OrderSide(campaign["side"]))):
            return
        try:
            super()._maybe_allocate(positions, summary)
        except _MissingEntryReport:
            self._stop_allocation(summary, "missing recorded allocation trend")

    def _confirm(self, symbol: str, direction: str = "bullish") -> Any:
        return self.observed_confirmation(symbol, direction)

    def _submit_execution_order(self, symbol: str, side: OrderSide, quantity: int, order_type: OrderType,
                                summary: LoopSummary, *, entry: bool = False, **kwargs: Any) -> PaperOrder:
        if (entry and side is OrderSide.SHORT and self.observed_borrow_required
                and symbol not in self.known_borrow and symbol not in self.broker.short_outcomes):
            self.borrow_gaps += 1
            summary.events.append(LoopEvent("research_borrow_gap", symbol, "no observed historical borrow decision"))
            raise ValueError("no observed historical borrow decision")
        if entry:
            self.broker.entry_fallback = bool(kwargs.get("fallback"))
            self.broker.residual_entry = bool(self.performance_store and self.performance_store.data.get("allocation"))
            self.broker.entry_plan = quantity
            self.broker.entry_book = None
        return super()._submit_execution_order(symbol, side, quantity, order_type, summary, entry=entry, **kwargs)

    def _select_candidate(self, snapshots: list[MarketSnapshot], summary: LoopSummary) -> tuple[ProfiledCandidate, bool] | None:
        try:
            return super()._select_candidate(snapshots, summary)
        except _MissingEntryReport:
            # Unknown is not a failed main read authorizing a weaker pick/fallback.
            self._confirmed_this_poll.clear()
            self._main_review.clear()
            return None


def run_research_backtest(timeline: Iterable[dict[str, Any]], config: BotConfig, directory: Path,
                          stress: ExecutionStress | None = None, *, starting_cash: float = 100000,
                          recorded: bool = False, logger_data: Path | None = None) -> dict[str, Any]:
    """Replay the production monitor over observed steps (a list or a lazily read chronological iterable).

    Joint replays require observed borrow for shorts and a restorable starting review ledger.
    The timed bracket strategy requires a report from this recorded entry check; a pass from another scan
    is not a new confirmation. Archived peak studies retain their original carry-forward semantics.
    """
    policy = research_strategy(config)
    return _run_observed_replay(timeline, policy, directory, stress or ExecutionStress(),
                                starting_cash=starting_cash, recorded=recorded, logger_data=logger_data)


def _chronological(timeline: Iterable[dict[str, Any]]) -> Iterator[tuple[datetime, dict[str, Any]]]:
    previous = None
    for step in timeline:
        when = datetime.fromisoformat(str(step["time"]))
        if when.tzinfo is None or (previous is not None and when <= previous):
            raise ValueError("research timeline must be timezone-aware and strictly chronological")
        previous = when
        yield when.astimezone(EASTERN), step


def _finite_volume(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


SETTLEMENT_ROUNDS = 4
SETTLEMENT_STEP = timedelta(milliseconds=250)


class _WaitCounter:
    """Longest run of polls a working limit order rested unfilled (an upper bound on the watchdog's poll counts).

    The chase knobs only act once an order has waited that many polls, so a replay whose orders never waited
    `min(old, new)` polls cannot differ between the two settings.
    """

    __slots__ = ("polls", "entry", "exit", "sided")

    def __init__(self, sided: bool) -> None:
        self.polls: dict[int, int] = {}
        self.entry = self.exit = 0
        self.sided = sided  # long-only replays: BUY orders are entries and SELL orders exits

    def observe(self, broker: PaperBroker) -> None:
        for order in broker.orders.values():
            if order.status is OrderStatus.OPEN and order.order_type in (OrderType.LIMIT, OrderType.MARKET):
                count = self.polls[order.order_id] = self.polls.get(order.order_id, 0) + 1
                if not self.sided or order.side is OrderSide.BUY:
                    self.entry = max(self.entry, count)
                if not self.sided or order.side is OrderSide.SELL:
                    self.exit = max(self.exit, count)


def _exit_in_flight(loop: MonitorLoop, broker: ResearchBroker, until: datetime | None = None) -> bool:
    """A latched, working or closing-minute exit whose recorded price path ends before the next step.

    A watch-list poll for another symbol does not prove this symbol's price path has ended.
    Only settle at the end of all recordings for the session.
    """
    session = get_trading_session(broker.now.astimezone(EASTERN).date())
    same_session = until is not None and session is not None and until < session.market_close
    if same_session:
        return False
    closing = session is not None and session.exit_time <= broker.now < session.market_close
    for symbol, position in broker.positions.items():
        plan = loop.exit_plans.get(symbol)
        if position.quantity and (closing or
                symbol in loop._pending_exits or (plan is not None and plan.liquidation_requested)):
            return True
    return False


def _settle_recorded_end(loop: MonitorLoop, broker: ResearchBroker, waits: _WaitCounter) -> int:
    """Settle exits still working when a recorded day's data ends; returns the loop errors seen.

    Timed replays can cross only unused depth on the actual fresh final book and cannot advance through an
    outage or erase rejection backoff. The following behavior applies only to archived peak studies.
    The recorder stops when the live position is closed, so the quote that triggered the live exit is the
    day's last quote and the replayed exit has no later quote to fill against. Exit orders working at that
    point fill once, in full, against that last observed book (limit, slippage and fees still apply, modeled
    partial fills, rejections and outages do not); a limit that does not cross that book leaves the position open.
    An exit the monitor holds back after a rejection (its cool-down is longer than any quote left to replay) is
    released and retried at that book, so a modeled rejection of the day's final exit cannot leave a phantom position.
    """
    session = get_trading_session(broker.now.date())
    errors = 0
    if broker.opening_only and broker.outage:
        return 0
    broker.settling = True
    broker.outage = False
    loop.snapshot_provider = lambda: []
    for symbol, position in broker.positions.items():
        if position.quantity and not broker.opening_only:
            loop._exit_blocked.pop(symbol, None)
            loop._exit_blocked_at.pop(symbol, None)
            loop._exit_retry.pop(symbol, None)
    for _ in range(SETTLEMENT_ROUNDS):
        when = broker.now + SETTLEMENT_STEP
        held = {symbol for symbol, position in broker.positions.items() if position.quantity}
        if not held or session is None or when >= session.market_close:
            break
        broker.now = when
        for symbol in held:
            book = broker.last_quotes.get(symbol)
            if broker.opening_only:
                if (book is not None and executable(book, when) and broker.quote_times.get(symbol) == book.asof
                        and (when < session.exit_time or book.asof >= session.exit_time)):
                    broker.process_quote(book)
            elif book is not None:
                broker.process_quote(replace(book, asof=when))
        waits.observe(broker)
        errors += sum(event.kind == "error" for event in loop.run_once().events)
    broker.settling = False
    return errors


@replay_calendar()
def _run_observed_replay(timeline: Iterable[dict[str, Any]], config: BotConfig, directory: Path, stress: ExecutionStress,
                         *, starting_cash: float, confirmation_override: Callable[[str], Any] | None = None,
                         allow_shorts: bool | None = None, recorded: bool = False,
                         logger_data: Path | None = None) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    ledger = _ReplayLedger(directory / "execution.json", "isolated-research")
    if ledger.data["trades"] or ledger.data["active"] or ledger.data["orders"] or ledger.data["fallback_scan_day"]:
        raise ValueError("research replay requires a fresh isolated directory")
    from .logger_evidence import logger_evidence, main_by_side, main_outcomes
    starting_cash *= stress.capital_multiplier
    broker = ResearchBroker(starting_cash, stress)
    broker.opening_only = config.timed_trailing_mode
    if config.timed_trailing_mode:
        broker.bracket_comparison = Comparison(config, stress)
    entry_limits = {tier: {"submitted": 0, "any_fill": 0, "fully_filled": 0} for tier in ("main", "fallback")}
    entries: list[tuple[PaperOrder, str]] = []
    if recorded and allow_shorts is None and logger_data is None and not config.timed_trailing_mode:
        allow_shorts = False
    from .target_objective import objectives
    steps = _chronological(timeline)
    first = next(steps, None)
    if first is None:
        ledger.flush()
        return {"trades": 0, "net_pnl": 0.0, "drawdown": 0.0, "loss_severity": 0.0,
                "first_entries": {}, "allocation_by_day": {},
                **({"rolling_reviews": summarize_rows([], fee_per_share=Decimal(str(stress.fee_per_share))),
                    "entry_signals": [], "quality_review": {},
                    "bracket_research": broker.bracket_comparison.report()} if config.timed_trailing_mode else {}),
                "open_exposure": False, "errors": 0, "missing_signals": 0, "fill_events": 0, "entry_limits": entry_limits,
                "closed_drawdown": 0.0, "win_rate": 0.0, "fees": 0.0, "gross_pnl": 0.0, "trade_keys": [],
                "on_time_exit_rate": 0.0, "missed_exit_windows": 0,
                "overnight_trades": 0, "overnight_gross_pnl": 0.0, "profit_reserve": 0.0,
                "wins": 0, "exit_attempts": 0, "on_time_exits": 0, "trade_returns": [], "traded_notional": 0.0,
                "order_attempts": 0, "max_entry_waits": 0, "max_exit_waits": 0,
                "by_day": {}, "flat_days": [], "entry_quote_gaps": 0, "exit_quote_gaps": 0, "truncated_exit_replay": 0,
                "main_trades": 0, "fallback_trades": 0, "target_exits": 0, "stop_exits": 0, "target_rate": 0.0,
                "main_by_side": main_by_side([]), "borrow_gaps": 0, "target_objectives": objectives([]),
                "realized_targets": 0, "realized_target_rate": 0.0}
    broker.now = first[0]
    archive = None
    seed_gap = 0
    min_confirmation = 0.5
    if logger_data is not None:
        from .topmovers import MoverListArchive
        archive = MoverListArchive(logger_data / "top_movers")
        seed = first[1].get("review_seed")
        if seed is None:
            seed_gap = 1
        else:
            payload = seed["ledger"]
            if payload["account_id"] != "isolated-research" or payload["active"] or payload["orders"]:
                raise ValueError("historical review seed must be isolated and flat")
            (directory / "execution.json").write_text(json.dumps(payload), encoding="utf-8")
            ledger = _ReplayLedger(directory / "execution.json", "isolated-research")
            min_confirmation = seed["min_confirmation"]
    initial_trades = len(ledger.data["trades"])
    current_signals: dict[str, Any] = {}
    missing = 0
    peak_input_gaps = 0
    exit_quote_gaps = 0
    entry_quote_gaps = 0
    share_limit_retries = 0
    audit = audit_counts()
    allocation_context = None
    pending_alternative = None
    protection_gaps = 0
    flat_by_day: dict[str, bool] = {}

    def confirmation(symbol: str, direction: str = "bullish") -> Any:
        nonlocal missing
        if confirmation_override is not None:
            return confirmation_override(symbol)
        record = current_signals.get(symbol, {}).get(direction)
        valid = (isinstance(record, dict) and type(record.get("passed")) is bool
                 and type(record.get("signals_present")) is int and record["signals_present"] >= 0
                 and type(record.get("score")) in (float, int) and math.isfinite(record["score"]))
        if valid:
            valid = entry_report_known(record, broker.now,
                                       max_age_seconds=ENTRY_CHAIN_SECONDS if config.timed_trailing_mode else None)
        if valid and config.timed_trailing_mode:
            from .selection_policy import replay_confirmation
            try:
                record = replay_confirmation(record, direction, config.confirmation_profile,
                                             min_score=loop.min_confirmation_score if archive is not None and not seed_gap else None)
            except ValueError:
                valid = False
        if not valid:
            missing += 1
            if loop._tape_check:
                raise _MissingEntryReport()
            return SimpleNamespace(passed=False, score=0.0, signals_present=0)
        return SimpleNamespace(**record)

    loop = _RecordedMonitor(broker, config, now_provider=lambda: broker.now, allow_entries=True, allow_shorts=allow_shorts,
                            performance_store=ledger, confirmation=lambda symbol: confirmation(symbol),
                            min_confirmation_score=min_confirmation)
    loop.observed_confirmation = confirmation
    if logger_data is not None:
        from .market_context import load_sectors
        loop._sectors = load_sectors(logger_data)
    broker.reduced_entry = loop.entry_reduced
    loop.recorded_decisions = config.timed_trailing_mode and (archive is not None or "selection_checks" in first[1])
    loop.observed_borrow_required = archive is not None or loop.recorded_decisions
    if archive is not None:
        ledger.ensure_top_movers(broker.now)
    peak_equity = Decimal(str(starting_cash))
    drawdown = Decimal("0")
    intent_times = {}
    errors = 0
    previous_day = first[0].date()
    income = Decimal("0")
    overnight_known: dict[str, bool] = {}
    waits = _WaitCounter(sided=recorded)
    daily_checks = {}
    totals = {}

    def close_audit(day):
        current = dict(errors=errors, missing_signals=missing+loop.trend_gaps,
                       entry_quote_gaps=entry_quote_gaps, exit_quote_gaps=exit_quote_gaps,
                       review_seed_gaps=seed_gap, borrow_gaps=loop.borrow_gaps, **audit)
        daily_checks[day.isoformat()] = {k:v-totals.get(k, 0) for k,v in current.items()}
        totals.update(current)

    for index, (when, step) in enumerate(chain((first,), steps)):
        if recorded and config.timed_trailing_mode and index and _exit_in_flight(loop, broker, when):
            errors += _settle_recorded_end(loop, broker, waits)
            flat_by_day[broker.now.date().isoformat()] = not bool(ledger.data["active"] or ledger.data["orders"])
        if when.date() != previous_day:
            close_audit(previous_day)
        broker.now = when
        # Closed prior sessions no longer have orders to reconcile. Retain the entry references for the
        # fill audit, without revisiting months of terminal orders on every subsequent book.
        if (config.timed_trailing_mode and when.date() != previous_day and not ledger.data["active"]
                and not ledger.data["orders"] and not ledger.data.get("allocation") and not loop.exit_plans
                and all(order.status is not OrderStatus.OPEN for order in broker.orders.values())):
            broker.orders.clear()
            broker._entry_cutoffs.clear()
            broker._submitted_at.clear()
            broker._short_fill_caps.clear()
            broker._covers.clear()
        if archive is not None:
            # The isolated monitor migrates a prior ledger on startup. Check each original
            # seed before that migration can make an older session appear current.
            if config.timed_trailing_mode and "review_seed" in step:
                saved = step["review_seed"]["ledger"].get("daily_reviews") or {}
                if saved.get("strategy") != STRATEGY_EPOCH:
                    seed_gap += 1
            from .logger_evidence import review_closed_days
            review_closed_days(ledger, archive, when)
        if config.timed_trailing_mode and scan_window_open(when, config.scan_lead_minutes):
            missing += int(bool(step.get("invalid_entry_snapshots")))
        for symbol, raw in step.get("peak_inputs", {}).items():
            observed = clean_peak_input(raw, when.timestamp())
            if observed is None:
                raise ValueError("invalid or incompatible peak observation in replay")
            prior = broker.peak_inputs.get(symbol, {})
            if prior.get("rules") != observed["rules"]:
                prior = {}
            broker.peak_inputs[symbol] = {**prior, **observed}
            loop._peak_bars.pop(symbol, None)
        elapsed_days = (when.date() - previous_day).days
        if elapsed_days > 0:
            borrowing = sum((abs(position.quantity) * position.average_price for position in broker.positions.values() if position.quantity < 0), Decimal("0"))
            cost = borrowing * Decimal(str(stress.borrow_daily_bps)) / 10000 * elapsed_days
            broker.cash -= cost
            broker.costs += cost
            previous_day = when.date()
        if recorded and not config.timed_trailing_mode:
            for symbol, directions in step.get("confirmations", {}).items():
                current_signals.setdefault(symbol, {}).update(directions)
        else:
            current_signals = step.get("confirmations", {})
        broker.shortable = {symbol for symbol, row in step.get("borrow", {}).items() if observed_borrow(row, when) is True}
        loop.known_borrow = {symbol: value for symbol, row in step.get("borrow", {}).items()
                             if (value := observed_borrow(row, when)) is not None}
        broker.short_outcomes = {}
        outcome = step.get("short_outcome") if recorded else None
        if isinstance(outcome, dict):
            symbol = outcome.get("symbol")
            previous = outcome.get("prior_fills", [])
            # A positive borrow observation cannot expand an order-specific fill.
            # An explicit denial still prevents the replay from borrowing.
            if (isinstance(symbol, str) and loop.known_borrow.get(symbol) is not False
                    and isinstance(previous, list)):
                fills: list[tuple[datetime, int]] = []
                for fill in [*previous, outcome]:
                    if not isinstance(fill, dict):
                        break
                    confirmed, quantity = source_time(fill.get("confirmed_at")), fill.get("quantity")
                    if (confirmed is None or confirmed < (fills[-1][0] if fills else when)
                            or confirmed.astimezone(EASTERN).date() != when.date()
                            or type(quantity) is not int or quantity <= (fills[-1][1] if fills else 0)):
                        break
                    fills.append((confirmed, quantity))
                else:
                    broker.short_outcomes[symbol] = fills
        # Eligibility is an instrument attribute: keep it across steps that only carry held-position quotes.
        overnight_known.update({str(symbol).upper(): allowed is True for symbol, allowed in step.get("overnight", {}).items()})
        broker.overnight_symbols = {symbol for symbol, allowed in overnight_known.items() if allowed}
        broker.halted = set(step.get("halted", []))
        broker.outage = bool(stress.outage_every and (index + 1) % stress.outage_every == 0)
        if broker.bracket_comparison is not None:
            broker.bracket_comparison.check_step(when, step, broker.outage)
        for action in step.get("corporate_actions", []):
            position = broker.positions.get(action["symbol"])
            if position is None or not position.quantity:
                continue
            if action["type"] == "dividend":
                amount = position.quantity * Decimal(str(action["amount"]))
                broker.cash += amount
                income += amount
            elif action["type"] == "split":
                ratio = Decimal(str(action["ratio"]))
                quantity = Decimal(position.quantity) * ratio
                if ratio <= 0 or quantity != quantity.to_integral_value() or any(order.status is OrderStatus.OPEN for order in broker.orders.values()):
                    raise ValueError("split with fractional shares or pending orders requires verified corporate-action handling")
                position.quantity = int(quantity)
                position.average_price /= ratio
                trade = ledger.data["active"].get(action["symbol"])
                if trade is not None:
                    for name in ("entry_quantity", "exit_quantity"):
                        adjusted = Decimal(trade[name]) * ratio
                        if adjusted != adjusted.to_integral_value():
                            raise ValueError("fractional split accounting unavailable")
                        trade[name] = int(adjusted)
                    ledger.save()
                    loop._entry_fills[action["symbol"]] = position.average_price
                plan = loop.exit_plans.get(action["symbol"])
                if plan is not None:
                    loop.exit_plans[action["symbol"]] = replace(plan, quantity=abs(position.quantity), target_price=plan.target_price / ratio,
                        stop_price=plan.stop_price / ratio)
        if config.timed_trailing_mode:
            from .exits import MAX_QUOTE_AGE_SECONDS, core_seconds_between
            for symbol, trade in ledger.data["active"].items():
                previous = broker.quote_times.get(symbol, datetime.fromisoformat(trade["opened_at"]))
                if core_seconds_between(previous, when) > MAX_QUOTE_AGE_SECONDS:
                    exit_quote_gaps += 1
        quotes = []
        night = equity_order_session(when) == "NIGHT"
        spread_multiplier = Decimal(str(stress.spread_multiplier)) * (
            Decimal(str(stress.night_spread_multiplier)) if night else Decimal("1"))
        campaign = loop.performance_store.data.get("allocation") if loop.performance_store else None
        reduced = bool(campaign and campaign.get("entry_reduced") is True)
        entry_window = entry_window_open(when, reduced=reduced) if config.timed_trailing_mode else order_window_open(when)
        if config.timed_trailing_mode and step.get("rejected_sizes") and not entry_window:
            # A grouped retry can straddle cutoff. Never backdate its final book or assume a prior rejection.
            entry_quote_gaps += 1
        if entry_window and (not config.timed_trailing_mode or step.get("snapshots")
                             or step.get("allocation_check") or campaign):
            spread_multiplier *= Decimal(str(stress.entry_spread_multiplier))
        for raw in step.get("quotes", []):
            quote = observed_quote(raw, when)
            if quote is None:
                broker.quote_times.pop(raw.get("symbol"), None)
                continue
            midpoint = (quote.bid + quote.ask) / 2
            width = (quote.ask - quote.bid) * spread_multiplier / 2
            quote = replace(quote, bid=max(Decimal("0.0001"), midpoint - width), ask=midpoint + width)
            # A quote can price an entry or follow that fill, never both. Synthetic
            # settlement books and residual closing depth bypass this observer.
            if broker.bracket_comparison is not None:
                broker.bracket_comparison.observe(when, quote, raw)
            broker.process_quote(quote)
            if (latest := broker.get_latest_quote(quote.symbol)) is not None:
                quotes.append(latest)
        quote_map = {quote.symbol: quote for quote in quotes}
        rows = [raw for raw in step.get("snapshots", []) if raw.get("symbol") in quote_map]
        bars = step.get("bars")
        if bars is not None:
            for symbol, minute, bar_open, bar_high, bar_low, bar_close, bar_volume in bars:
                broker.load_minute_bar(symbol, PeakBar(minute, bar_open, bar_high, bar_low, bar_close,
                                                       bar_volume or 0.0), bar_volume is not None)
        else:
            volumes = {raw["symbol"]: _finite_volume(raw.get("volume")) for raw in rows}
            for symbol, quote in quote_map.items():
                if quote.reference_price_basis == "observed_trade":
                    broker.observe_trade(symbol, when, float(quote.last), volumes.get(symbol))
        # Discovery and execution are separate observations. Only an explicit, bounded
        # recorded comparison can reuse the M5 window open when the roster was ranked.
        loop.roster_observed_at = None
        if "roster_observed_at" in step:
            observed_at = source_time(step["roster_observed_at"])
            if (not recorded or not step.get("snapshots") or not isinstance(step.get("selection_checks"), dict)
                    or step.get("allocation_check") or observed_at is None or not _same_roster_chain(observed_at, when)):
                raise ValueError("invalid recorded roster observation time")
            loop.roster_observed_at = observed_at.astimezone(EASTERN)
        snapshots = []
        if not broker.outage:
            for raw in step.get("snapshots", []) if config.timed_trailing_mode else rows:
                snapshot = _snapshot_from(raw, when=loop._snapshot_time())
                quote = quote_map.get(snapshot.symbol)
                # Discovery ranks the original roster before the execution book is requested.
                # Repricing only the checked symbols here changes which book the replay needs.
                if quote is not None and not (config.timed_trailing_mode and "selection_checks" in step):
                    snapshot = replace(snapshot, bid=float(quote.bid), ask=float(quote.ask))
                snapshots.append(snapshot)
        if loop.recorded_decisions:
            roster = iter((snapshots,))
            loop.snapshot_provider = lambda: next(roster, [])
        else:
            loop.snapshot_provider = lambda: snapshots
        loop.decision_poll = not config.timed_trailing_mode or bool(step.get("snapshots"))
        loop.allocation_check = step.get("allocation_check") is True
        checks = config.timed_trailing_mode and (loop.decision_poll or loop.allocation_check)
        loop.selection_checks = (dict(step.get("selection_checks", {})) if checks
                                 and (loop.recorded_decisions or "selection_checks" in step) else None)
        broker.rejected_sizes = step.get("rejected_sizes", {}) if checks else {}
        loop.trace = (DecisionTrace(step["decision_trace"], when, loop.roster_observed_at, spread_multiplier,
                                    allocation=loop.allocation_check, final_books=step.get("quotes", []),
                                    allocation_context=allocation_context)
                      if checks and "decision_trace" in step else None)
        if loop.allocation_check or (loop.trace is not None and loop.trace.entry is not None):
            allocation_context = loop.trace.allocation_context if loop.trace is not None else None
        if loop.selection_checks is not None:
            if loop.trace is not None and loop.trace.alternate_symbols:
                from .ranking_trends import replay_checks
                replay_checks(loop.selection_checks, step["decision_trace"], loop.trace, when, loop.allocation_check)
            # An earlier poll's cached book cannot stand in for this comparison.
            for symbol in {s.symbol for s in snapshots} | set(loop.selection_checks):
                if symbol not in quote_map:
                    broker.quote_times.pop(symbol, None)
        if not broker.outage:
            if config.daily_peak_mode and not config.timed_trailing_mode and recorded:
                for symbol in ledger.data["active"]:
                    observed = broker.peak_inputs.get(symbol)
                    if (observed is None or observed["rules"] != STUDY_RULES
                            or not 0 <= when.timestamp() - observed["asof"] <= 90 or not observed.get("bars")
                            or when.timestamp() - (observed["bars"][-1][0] + 1) * 60 > 90):
                        peak_input_gaps += 1
            waits.observe(broker)
            # A watcher book between scans must not consume a consecutive confirmation pass.
            poll = (loop.run_once() if loop.decision_poll or ledger.data["active"] or ledger.data["orders"]
                    or ledger.data.get("allocation") or loop.exit_plans else LoopSummary())
            replayed = []
            for entry in poll.entries:
                record = ledger.data["orders"][ledger.key(entry)]
                replayed.append(dict(symbol=entry.symbol, side=entry.side.value, quantity=entry.quantity,
                                     fallback=bool(record.get("fallback"))))
                entries.append((entry, "fallback" if record.get("fallback") else "main"))
            # A different name may need another allocation check after
            # the paper account finished buying. A missing checkpoint cannot
            # turn a partial allocation into validated full-budget evidence.
            if pending_alternative is not None and not ledger.data.get("allocation"):
                if not (loop.allocation_check and loop.trace is not None
                        and pending_alternative in loop.trace.alternate_symbols
                        and ("allocation", pending_alternative) not in loop.trace.alternates):
                    audit["gaps"] += 1
                pending_alternative = None
            if loop.trace and not loop.allocation_check and ledger.data.get("allocation"):
                name = ledger.data["allocation"]["symbol"]
                if name in loop.trace.alternate_symbols and any(r["symbol"] == name for r in replayed):
                    pending_alternative = name
            if checks and (loop.recorded_decisions or "decision_trace" in step):
                compare(audit, loop.trace, replayed, allocation=loop.allocation_check)
                if loop.trace is not None and loop.trace.entry is not None:
                    daily = broker.allocation_day(when.astimezone(EASTERN).date().isoformat())
                    key = "legacy_depth_capped" if loop.trace.depth_capped else "uncapped"
                    counts = daily.setdefault("recorded_submissions", {})
                    counts[key] = counts.get(key, 0) + 1
                if loop.allocation_check:
                    # Distinct from the initial pick. Normalized capital can
                    # change both the count and size of follow-up submissions.
                    day = when.astimezone(EASTERN).date().isoformat()
                    compare(broker.allocation_day(day)["audit"], loop.trace, replayed)
            for event in poll.events:
                if event.kind == "protection_gap":
                    protection_gaps += 1
                elif event.kind == "entry":
                    intent_times[event.symbol] = when.isoformat()
                elif event.kind == "error":
                    errors += 1
                elif event.kind == "share_limit_retry":
                    share_limit_retries += 1
                elif (config.timed_trailing_mode and event.kind == "quote_rejected"
                      and (scan_window_open(when, config.scan_lead_minutes) or (loop.allocation_check and entry_window))
                      # Use the immutable recording. The single-use trend queue
                      # may already have consumed this observed no-book event.
                      and (step.get("selection_checks") or {}).get(event.symbol) != "no_book"):
                    entry_quote_gaps += 1
        for symbol, trade in ledger.data["active"].items():
            if "research_intent" not in trade:
                trade["research_intent"] = intent_times.get(symbol)
                ledger.save()
        equity = broker.cash + sum((position.quantity * broker.last_quotes[symbol].last
                                   for symbol, position in broker.positions.items() if symbol in broker.last_quotes), Decimal("0"))
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            drawdown = max(drawdown, (peak_equity - equity) / peak_equity)
        flat_by_day[when.date().isoformat()] = not bool(ledger.data["active"] or ledger.data["orders"])
    if pending_alternative is not None:
        audit["gaps"] += 1
    session = get_trading_session(broker.now.date())
    truncated_peak_replay = int(bool(recorded and config.daily_peak_mode and not config.timed_trailing_mode and ledger.data["active"]
                                    and session is not None and broker.now < session.exit_time))
    if recorded and not config.timed_trailing_mode:
        errors += _settle_recorded_end(loop, broker, waits)
    elif recorded and _exit_in_flight(loop, broker):
        errors += _settle_recorded_end(loop, broker, waits)
        flat_by_day[broker.now.date().isoformat()] = not bool(ledger.data["active"] or ledger.data["orders"])
    close_audit(previous_day)
    ledger.flush()
    for order, tier in entries:
        counts = entry_limits[tier]
        counts["submitted"] += 1
        counts["any_fill"] += order.filled_quantity > 0
        counts["fully_filled"] += order.filled_quantity == order.quantity
    completed = ledger.data["trades"][initial_trades:]
    gross = sum((Decimal(trade["realized_pnl_usd"]) for trade in completed), Decimal("0"))
    returns = [Decimal(trade["realized_pnl_usd"]) / Decimal(trade["entry_notional"]) for trade in completed]
    closed_equity = 1.0
    closed_peak = 1.0
    closed_drawdown = 0.0
    trade_returns = []
    for trade in completed:
        net = float(Decimal(trade["realized_pnl_usd"]) - Decimal(str(stress.fee_per_share)) * (trade["entry_quantity"] + trade["exit_quantity"]))
        trade_returns.append(net / float(trade["entry_notional"]))
        closed_equity *= 1 + net / float(trade["entry_notional"])
        closed_peak = max(closed_peak, closed_equity)
        closed_drawdown = max(closed_drawdown, (closed_peak - closed_equity) / closed_peak)
    # Both tiers may stop early or fill during the closing minute; the bell is the deadline.
    attempts = completed + list(ledger.data["active"].values())
    on_time = 0
    missed = 0
    for trade in attempts:
        session = get_trading_session(datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN).date())
        completed_at = trade.get("last_exit_fill_at") if trade["exit_quantity"] == trade["entry_quantity"] else None
        timely = session is not None and completed_at is not None and datetime.fromisoformat(completed_at) < session.market_close
        on_time += int(timely)
        missed += int(not timely and session is not None and broker.now >= session.market_close)
    wins = sum(trade["outcome"] == "win" for trade in completed)
    # Entry orders still working when a recorded day ends are DAY orders that lapse at the bell, not exposure.
    exposed = (bool(ledger.data["active"]) or any(position.quantity for position in broker.positions.values())
               if recorded and not config.timed_trailing_mode else bool(ledger.data["active"] or ledger.data["orders"]))
    by_day = {day: {"net_pnl": 0.0, "trades": 0} for day in flat_by_day}
    for trade in completed:
        day = datetime.fromisoformat(trade["last_exit_fill_at"]).astimezone(EASTERN).date().isoformat()
        by_day[day]["trades"] += 1
        by_day[day]["net_pnl"] += float(Decimal(trade["realized_pnl_usd"]) - Decimal(str(stress.fee_per_share)) * (
            trade["entry_quantity"] + trade["exit_quantity"]))
    main_completed = [trade for trade in completed if trade.get("fallback") is not True]
    target_exits = sum(trade.get("exit_trigger") == "take_profit_order" for trade in main_completed)
    fee = Decimal(str(stress.fee_per_share))
    evidence = logger_evidence(completed, archive, fee) if archive is not None else None
    # Only after the entire simulation has finished can a final board be used
    # to score its results. Never count pre-window review seed positions.
    feedback = {}
    if config.timed_trailing_mode:
        feedback["rolling_reviews"] = (
            summarize_rows(({**row, "strategy": trade.get("strategy"),
                             "promotion_eligible": trade.get("promotion_eligible", True)}
                            for trade, row in zip(completed, evidence["rows"], strict=True)), fee_per_share=fee)
            if evidence is not None else ledger.rolling_reviews(start=initial_trades, fee_per_share=fee))
    sides = main_by_side(evidence["rows"] if evidence else [
        {"main": True, "direction": trade["direction"], **main_outcomes(trade, fee)} for trade in main_completed])
    realized_targets = sum(group["realized_targets"] for group in sides.values())
    from .excursions import campaign_report
    from .logger_evidence import fallback_outcomes
    graded_rows = evidence["rows"] if evidence is not None else [
        {"main": not trade.get("fallback", False),
         **(fallback_outcomes(trade, fee) if trade.get("fallback") else main_outcomes(trade, fee))}
        for trade in completed]
    from .ranking_policy import trace
    if config.timed_trailing_mode:
        # Only settled replay entries. No seed trades, notional amounts or identifiers.
        feedback["entry_signals"] = [
            dict(trade["entry_signals"], realized_target=grade.get("realized_target"),
                 exit_trigger=trade.get("exit_trigger"), net_positive=grade["net_pnl"] > 0)
            for trade, grade in zip(completed, graded_rows, strict=True)
            if trade.get("entry_signals")]
        from .learning_audit import execution_review
        feedback["learning_review"] = execution_review(feedback["entry_signals"])
        feedback["quality_review"] = loop.quality_review()
        feedback["bracket_research"] = broker.bracket_comparison.report(broker.allocation_by_day)
    broker.finish_entry_samples()
    for trade in attempts:
        if trade.get("allocation_budget_usd"):
            day = datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN).date().isoformat()
            budget = Decimal(trade["allocation_budget_usd"])
            if budget > 0:
                broker.allocation_day(day).update(
                    modeled_budget_fraction=float(Decimal(trade["entry_notional"]) / budget),
                    stop_reason=trade.get("allocation_stop_reason"))
    return {"target_objectives": objectives(graded_rows), **feedback,
            "first_entries": broker.first_entries,
            "allocation_by_day": broker.allocation_by_day,
            **({"ranking_trace": trace(config, loop.ranking_decisions)} if config.timed_trailing_mode else {}),
            "execution_paths": campaign_report(loop.campaign_paths.completed if loop.campaign_paths else []),
            **({"logger_evidence": evidence, "review_seed_gaps": seed_gap} if evidence is not None else {}),
            "borrow_gaps": loop.borrow_gaps, "main_by_side": sides, "decision_audit": audit,
            "replay_checks": daily_checks,
            "entry_requests_above_displayed": broker.requests_above_displayed,
            "protection_throttles": broker.protection_throttles,
            "protection_gap_alerts": protection_gaps,
            "trades": len(completed), "net_pnl": float(gross - broker.costs + income), "drawdown": float(drawdown),
            "main_trades": len(main_completed), "fallback_trades": len(completed) - len(main_completed),
            "target_exits": target_exits,
            "stop_exits": sum(trade.get("exit_trigger") in FORCED_EXIT_TRIGGERS for trade in main_completed),
            "target_rate": target_exits / len(main_completed) if main_completed else 0.0,
            "realized_targets": realized_targets,
            "realized_target_rate": realized_targets / len(main_completed) if main_completed else 0.0,
            "peak_input_gaps": peak_input_gaps, "truncated_peak_replay": truncated_peak_replay,
            "entry_quote_gaps": entry_quote_gaps, "share_limit_retries": share_limit_retries,
            "max_entry_request": broker.max_entry_request, "extended_entries": broker.extended_entries,
            "share_limit_rejections": broker.share_limit_rejections, "trend_gaps": loop.trend_gaps,
            "exit_quote_gaps": exit_quote_gaps,
            "truncated_exit_replay": int(config.timed_trailing_mode and exposed),
            "by_day": by_day, "flat_days": [day for day, flat in flat_by_day.items() if flat],
            "exit_metric": "before_entry_session_close",
            "on_time_exit_rate": on_time / len(attempts) if attempts else 0.0, "missed_exit_windows": missed,
            "closed_drawdown": closed_drawdown,
            "loss_severity": float(max((-value for value in returns if value < 0), default=Decimal("0"))),
            "win_rate": wins / len(returns) if returns else 0.0,
            "open_exposure": exposed,
            "wins": wins, "exit_attempts": len(attempts), "on_time_exits": on_time, "trade_returns": trade_returns,
            "order_attempts": broker.order_attempts, "max_entry_waits": waits.entry, "max_exit_waits": waits.exit,
            "traded_notional": float(sum((Decimal(trade["entry_notional"]) for trade in completed), Decimal("0"))),
            "errors": errors, "missing_signals": missing + loop.trend_gaps,
            "fill_events": broker.fill_events, "entry_limits": entry_limits, "fees": float(broker.costs), "gross_pnl": float(gross),
            "overnight_trades": sum(trade.get("overnight_hold") is True for trade in completed),
            "overnight_gross_pnl": float(sum((Decimal(trade["realized_pnl_usd"]) for trade in completed
                                              if trade.get("overnight_hold") is True), Decimal("0"))),
            "profit_reserve": float(Decimal(str(ledger.data["profit_reserve_usd"]))),
            "trade_keys": [f"{trade['symbol']}:{trade['direction']}:{trade['research_intent']}" for trade in completed if trade.get("research_intent")]}
