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
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Any, Callable, Iterable

from .config import BotConfig, regular_session_strategy
from .execution_evidence import align_observations, executable, fresh, observed_borrow, observed_quote, source_time
from .monitor import LoopSummary, MonitorLoop
from .paper import OrderSide, OrderStatus, OrderType, PaperOrder, PaperBroker, Position, Quote
from .screen import MarketSnapshot, ProfiledCandidate
from .schedule import EASTERN, equity_order_session, extended_close, get_trading_session, order_window_open, trading_period_day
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

    @property
    def win_rate(self) -> float:
        return self.wins / self.total_trades if self.total_trades else 0.0


def _snapshot_from(data: dict[str, Any], *, when: datetime | None = None) -> MarketSnapshot:
    from .selection_signals import validate
    return validate(MarketSnapshot(
        symbol=str(data["symbol"]),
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
        gainer_rank=int(data["gainer_rank"]) if data.get("gainer_rank") is not None else None,
        loser_rank=int(data["loser_rank"]) if data.get("loser_rank") is not None else None,
        same_time_relative_volume=float(data["same_time_relative_volume"]) if data.get("same_time_relative_volume") is not None else None,
        market_relative_strength=float(data["market_relative_strength"]) if data.get("market_relative_strength") is not None else None,
        selection_history_days=int(data.get("selection_history_days", 0)),
        selection_asof=data.get("selection_asof"),
        selection_rules=data.get("selection_rules"),
    ), when)


def _quote_from(data: dict[str, Any]) -> Quote:
    quote = Quote(
        str(data["symbol"]).upper(),
        Decimal(str(data["bid"])),
        Decimal(str(data["ask"])),
        Decimal(str(data["last"])),
        Decimal(str(data["bid_volume"])) if data.get("bid_volume") is not None else None,
        Decimal(str(data["ask_volume"])) if data.get("ask_volume") is not None else None,
        asof=source_time(data.get("asof")),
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
    config = config or regular_session_strategy(BotConfig())
    result = BacktestResult()
    if not timeline:
        return result
    with TemporaryDirectory(prefix="tradebot-backtest-", dir=Path.cwd()) as directory:
        if config.daily_peak_mode:
            config = regular_session_strategy(config)
            metrics = _run_observed_replay(merge_observations(timeline), config, Path(directory),
                                           ExecutionStress(slippage_bps=0, fee_per_share=0),
                                           starting_cash=starting_cash, confirmation_override=confirmation,
                                           allow_shorts=allow_shorts)
            if metrics["errors"]:
                raise RuntimeError(f"backtest encountered {metrics['errors']} poll errors")
            result.open_exposure, result.missing_signals = metrics["open_exposure"], metrics["missing_signals"]
            return _tally(json.loads((Path(directory) / "execution.json").read_text(encoding="utf-8"))["trades"], result)
        broker = _ReplayBroker(starting_cash)
        broker.now = datetime.fromisoformat(str(timeline[0]["time"]))
        ledger = EquityPerformanceStore(Path(directory) / "execution.json", "offline")
        managed = config.full_account_allocation or config.trade_review_enabled
        loop = MonitorLoop(broker, config, confirmation=confirmation, now_provider=lambda: broker.now,
                           allow_entries=True, allow_shorts=allow_shorts, performance_store=ledger if managed else None)
        for step in timeline:
            broker.now = datetime.fromisoformat(str(step["time"]))
            snapshots = [_snapshot_from(raw) for raw in step.get("snapshots", [])]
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
    # Applies while entries may be placed (the open to the closing minute): thin-book stress.
    entry_spread_multiplier: float = 1.0
    entry_partial_fraction: float = 1.0
    reject_stops: bool = False


class _ReplayBroker(PaperBroker):
    """Paper buying power and DAY order expiry on the simulated exchange clock."""

    def __init__(self, starting_cash: float) -> None:
        super().__init__(starting_cash)
        self._now: datetime | None = None
        self._expirations: dict[int, datetime] = {}
        self.quote_times: dict[str, datetime] = {}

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
        if any(order.status is OrderStatus.OPEN and details == (
            order.symbol, order.side, order.quantity, order.order_type, order.limit_price, order.stop_price,
            order.trading_session, order.time_in_force,
        ) for order in self.orders.values()):
            # Webull refuses a second working order whose details match an existing one exactly.
            raise RuntimeError("OPENAPI_SIM_REJECTION: Duplicate Order. You already have an existing order "
                               "with the exact same order details.")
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


class ResearchBroker(_ReplayBroker):
    def __init__(self, starting_cash: float, stress: ExecutionStress) -> None:
        super().__init__(starting_cash)
        self.stress = stress
        self.shortable: set[str] = set()
        self.halted: set[str] = set()
        self._processed_books: dict[str, datetime] = {}
        self.costs = Decimal("0")
        self.order_attempts = 0
        self.fill_events = 0
        self.outage = False
        self._entry_cutoffs: dict[int, datetime] = {}
        self._submitted_at: dict[int, datetime] = {}

    def get_latest_quote(self, symbol: str) -> Quote | None:
        if self.outage or symbol in self.halted:
            return None
        return super().get_latest_quote(symbol)

    def submit_order(self, symbol: str, side: OrderSide, quantity: int, order_type: OrderType,
                     *, trading_session: str = "CORE", **kwargs: Any) -> PaperOrder:
        self.order_attempts += 1
        if quantity > 199999:
            raise RuntimeError("OPENAPI_SIM_REJECTION: quantity unavailable")
        if order_type is OrderType.STOP and self.stress.reject_stops:
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled stop rejection")
        if side is OrderSide.SHORT and (self.stress.disable_borrow or symbol not in self.shortable):
            raise RuntimeError("OPENAPI_SIM_REJECTION: historical borrow unavailable")
        if trading_session == "NIGHT":
            # Webull overnight: buy-side only (shorts 417), eligible instruments only.
            if side is OrderSide.SHORT:
                raise RuntimeError("OPENAPI_SIM_REJECTION: invalid support_trading_session, value: NIGHT")
            if symbol not in self.overnight_symbols:
                raise RuntimeError("OPENAPI_SIM_REJECTION: instrument not eligible for overnight trading")
        if trading_session != "CORE" and order_type is not OrderType.LIMIT:
            raise RuntimeError("OPENAPI_SIM_REJECTION: outside-hours market order")
        if self.stress.reject_every and self.order_attempts % self.stress.reject_every == 0:
            raise RuntimeError("OPENAPI_SIM_REJECTION: modeled rejection")
        order = super().submit_order(symbol, side, quantity, order_type, trading_session=trading_session, **kwargs)
        self._submitted_at[order.order_id] = self.now
        position = self.get_position(symbol)
        entry = side is OrderSide.SHORT or (side is OrderSide.BUY and (not position or position.quantity >= 0))
        if entry and order_window_open(self.now):
            # A sparse tape must not fill a resting entry with a post-window quote.
            session = get_trading_session(self.now.date())
            assert session is not None
            self._entry_cutoffs[order.order_id] = session.exit_time
        order.client_order_id = kwargs.get("client_order_id") or f"simulation-{order.order_id}"
        return order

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
        if previous is not None and quote.asof <= previous:
            return []  # a cached book isn't another opportunity to fill at the same depth
        self.last_quotes[quote.symbol] = quote
        self._processed_books[quote.symbol] = self.quote_times[quote.symbol] = quote.asof
        session = equity_order_session(self.now)
        if quote.symbol in self.halted or session == "CLOSED":
            return []
        if session == "NIGHT" and quote.symbol not in self.overnight_symbols:
            return []
        partial = self.stress.partial_fraction * (self.stress.night_partial_fraction if session == "NIGHT" else 1.0)
        if order_window_open(self.now):
            partial *= self.stress.entry_partial_fraction
        filled = []
        assert quote.ask_volume is not None and quote.bid_volume is not None
        depth_left = {True: int(quote.ask_volume), False: int(quote.bid_volume)}
        for order in list(self.orders.values()):
            if order.status is not OrderStatus.OPEN or order.symbol != quote.symbol:
                continue
            if quote.asof < self._submitted_at[order.order_id]:
                continue
            if order.side is OrderSide.SHORT and (order.symbol not in self.shortable or self.stress.disable_borrow):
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
            quantity = min(remaining, max(1, int(remaining * partial)), depth_left[buy])
            fee_per_share = Decimal(str(self.stress.fee_per_share))
            position = self.get_position(quote.symbol)
            if order.side is OrderSide.SHORT or (order.side is OrderSide.BUY and (not position or position.quantity >= 0)):
                affordable = int(self.get_buying_power() / (price + fee_per_share))
                quantity = min(quantity, affordable)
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
            fee = fee_per_share * quantity
            self.cash -= fee
            self.costs += fee
            self.fill_events += 1
            filled.append(order)
        return filled


class _MissingEntryReport(Exception):
    pass


class _RecordedMonitor(MonitorLoop):
    observed_confirmation: Callable[[str, str], Any]

    def _confirm(self, symbol: str, direction: str = "bullish") -> Any:
        return self.observed_confirmation(symbol, direction)

    def _select_candidate(self, snapshots: list[MarketSnapshot], summary: LoopSummary) -> tuple[ProfiledCandidate, bool] | None:
        try:
            return super()._select_candidate(snapshots, summary)
        except _MissingEntryReport:
            # Unknown is not a failed main read authorizing a weaker pick/fallback.
            self._confirmed_this_poll.clear()
            self._main_review.clear()
            return None


def run_research_backtest(timeline: list[dict[str, Any]], config: BotConfig, directory: Path,
                          stress: ExecutionStress | None = None, *, starting_cash: float = 100000) -> dict[str, Any]:
    return _run_observed_replay(timeline, regular_session_strategy(config), directory, stress or ExecutionStress(),
                                starting_cash=starting_cash)


def _run_observed_replay(timeline: list[dict[str, Any]], config: BotConfig, directory: Path, stress: ExecutionStress,
                         *, starting_cash: float, confirmation_override: Callable[[str], Any] | None = None,
                         allow_shorts: bool | None = None) -> dict[str, Any]:
    directory.mkdir(parents=True, exist_ok=True)
    ledger = EquityPerformanceStore(directory / "execution.json", "isolated-research")
    if ledger.data["trades"] or ledger.data["active"] or ledger.data["orders"] or ledger.data["fallback_scan_day"]:
        raise ValueError("research replay requires a fresh isolated directory")
    broker = ResearchBroker(starting_cash, stress)
    entry_limits = {tier: {"submitted": 0, "any_fill": 0, "fully_filled": 0} for tier in ("main", "fallback")}
    limit_tiers: dict[int, str] = {}
    ordered = []
    previous = None
    for step in timeline:
        when = datetime.fromisoformat(str(step["time"]))
        if when.tzinfo is None or (previous is not None and when <= previous):
            raise ValueError("research timeline must be timezone-aware and strictly chronological")
        ordered.append((when.astimezone(EASTERN), step))
        previous = when
    if not ordered:
        return {"trades": 0, "net_pnl": 0.0, "drawdown": 0.0, "loss_severity": 0.0,
                "open_exposure": False, "errors": 0, "missing_signals": 0, "fill_events": 0, "entry_limits": entry_limits,
                "closed_drawdown": 0.0, "win_rate": 0.0, "fees": 0.0, "gross_pnl": 0.0, "trade_keys": [],
                "on_time_exit_rate": 0.0, "missed_exit_windows": 0,
                "overnight_trades": 0, "overnight_gross_pnl": 0.0, "profit_reserve": 0.0}
    broker.now = ordered[0][0]
    current_signals: dict[str, Any] = {}
    missing = 0

    def confirmation(symbol: str, direction: str = "bullish") -> Any:
        nonlocal missing
        if confirmation_override is not None:
            return confirmation_override(symbol)
        record = current_signals.get(symbol, {}).get(direction)
        valid = (isinstance(record, dict) and type(record.get("passed")) is bool
                 and type(record.get("signals_present")) is int and record["signals_present"] >= 0
                 and type(record.get("score")) in (float, int) and math.isfinite(record["score"]))
        if valid:
            stamp = source_time(record.get("asof"))
            valid = stamp is not None and stamp <= broker.now
        if not valid:
            missing += 1
            if loop._tape_check:
                raise _MissingEntryReport()
            return SimpleNamespace(passed=False, score=0.0, signals_present=0)
        return SimpleNamespace(**record)

    loop = _RecordedMonitor(broker, config, now_provider=lambda: broker.now, allow_entries=True, allow_shorts=allow_shorts,
                            performance_store=ledger, confirmation=lambda symbol: confirmation(symbol))
    loop.observed_confirmation = confirmation
    peak_equity = Decimal(str(starting_cash))
    drawdown = Decimal("0")
    intent_times = {}
    errors = 0
    previous_day = ordered[0][0].date()
    income = Decimal("0")
    overnight_known: dict[str, bool] = {}
    for index, (when, step) in enumerate(ordered):
        broker.now = when
        elapsed_days = (when.date() - previous_day).days
        if elapsed_days > 0:
            borrowing = sum((abs(position.quantity) * position.average_price for position in broker.positions.values() if position.quantity < 0), Decimal("0"))
            cost = borrowing * Decimal(str(stress.borrow_daily_bps)) / 10000 * elapsed_days
            broker.cash -= cost
            broker.costs += cost
            previous_day = when.date()
        current_signals = step.get("confirmations", {})
        broker.shortable = {symbol for symbol, row in step.get("borrow", {}).items() if observed_borrow(row, when) is True}
        # Eligibility is an instrument attribute: keep it across steps that only carry held-position quotes.
        overnight_known.update({str(symbol).upper(): allowed is True for symbol, allowed in step.get("overnight", {}).items()})
        broker.overnight_symbols = {symbol for symbol, allowed in overnight_known.items() if allowed}
        broker.halted = set(step.get("halted", []))
        broker.outage = bool(stress.outage_every and (index + 1) % stress.outage_every == 0)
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
        quotes = []
        night = equity_order_session(when) == "NIGHT"
        spread_multiplier = Decimal(str(stress.spread_multiplier)) * (
            Decimal(str(stress.night_spread_multiplier)) if night else Decimal("1"))
        if order_window_open(when):
            spread_multiplier *= Decimal(str(stress.entry_spread_multiplier))
        for raw in step.get("quotes", []):
            quote = observed_quote(raw, when)
            if quote is None:
                broker.quote_times.pop(raw.get("symbol"), None)
                continue
            midpoint = (quote.bid + quote.ask) / 2
            width = (quote.ask - quote.bid) * spread_multiplier / 2
            quote = replace(quote, bid=max(Decimal("0.0001"), midpoint - width), ask=midpoint + width)
            broker.process_quote(quote)
            if (latest := broker.get_latest_quote(quote.symbol)) is not None:
                quotes.append(latest)
        quote_map = {quote.symbol: quote for quote in quotes}
        snapshots = [replace(snapshot, bid=float(quote_map[snapshot.symbol].bid), ask=float(quote_map[snapshot.symbol].ask))
                     for snapshot in (_snapshot_from(raw) for raw in step.get("snapshots", []))
                     if snapshot.symbol in quote_map and not broker.outage]
        loop.snapshot_provider = lambda: snapshots
        if not broker.outage:
            poll = loop.run_once()
            for entry in poll.entries:
                record = ledger.data["orders"][ledger.key(entry)]
                limit_tiers[entry.order_id] = "fallback" if record.get("fallback") else "main"
            for event in poll.events:
                if event.kind == "entry":
                    intent_times[event.symbol] = when.isoformat()
                elif event.kind == "error":
                    errors += 1
        for symbol, trade in ledger.data["active"].items():
            if "research_intent" not in trade:
                trade["research_intent"] = intent_times.get(symbol)
                ledger.save()
        equity = broker.cash + sum((position.quantity * broker.last_quotes[symbol].last
                                   for symbol, position in broker.positions.items() if symbol in broker.last_quotes), Decimal("0"))
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            drawdown = max(drawdown, (peak_equity - equity) / peak_equity)
    for order_id, tier in limit_tiers.items():
        order = broker.orders[order_id]
        counts = entry_limits[tier]
        counts["submitted"] += 1
        counts["any_fill"] += order.filled_quantity > 0
        counts["fully_filled"] += order.filled_quantity == order.quantity
    gross = sum((Decimal(trade["realized_pnl_usd"]) for trade in ledger.data["trades"]), Decimal("0"))
    returns = [Decimal(trade["realized_pnl_usd"]) / Decimal(trade["entry_notional"]) for trade in ledger.data["trades"]]
    closed_equity = 1.0
    closed_peak = 1.0
    closed_drawdown = 0.0
    for trade in ledger.data["trades"]:
        net = float(Decimal(trade["realized_pnl_usd"]) - Decimal(str(stress.fee_per_share)) * (trade["entry_quantity"] + trade["exit_quantity"]))
        closed_equity *= 1 + net / float(trade["entry_notional"])
        closed_peak = max(closed_peak, closed_equity)
        closed_drawdown = max(closed_drawdown, (closed_peak - closed_equity) / closed_peak)
    # Both tiers may stop early or fill during the closing minute; the bell is the deadline.
    attempts = ledger.data["trades"] + list(ledger.data["active"].values())
    on_time = 0
    missed = 0
    for trade in attempts:
        session = get_trading_session(datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN).date())
        completed_at = trade.get("last_exit_fill_at") if trade["exit_quantity"] == trade["entry_quantity"] else None
        timely = session is not None and completed_at is not None and datetime.fromisoformat(completed_at) < session.market_close
        on_time += int(timely)
        missed += int(not timely and session is not None and broker.now >= session.market_close)
    return {"trades": len(ledger.data["trades"]), "net_pnl": float(gross - broker.costs + income), "drawdown": float(drawdown),
            "on_time_exit_rate": on_time / len(attempts) if attempts else 0.0, "missed_exit_windows": missed,
            "closed_drawdown": closed_drawdown,
            "loss_severity": float(max((-value for value in returns if value < 0), default=Decimal("0"))),
            "win_rate": sum(trade["outcome"] == "win" for trade in ledger.data["trades"]) / len(returns) if returns else 0.0,
            "open_exposure": bool(ledger.data["active"] or ledger.data["orders"]),
            "errors": errors, "missing_signals": missing,
            "fill_events": broker.fill_events, "entry_limits": entry_limits, "fees": float(broker.costs), "gross_pnl": float(gross),
            "overnight_trades": sum(trade.get("overnight_hold") is True for trade in ledger.data["trades"]),
            "overnight_gross_pnl": float(sum((Decimal(trade["realized_pnl_usd"]) for trade in ledger.data["trades"]
                                              if trade.get("overnight_hold") is True), Decimal("0"))),
            "profit_reserve": float(Decimal(str(ledger.data["profit_reserve_usd"]))),
            "trade_keys": [f"{trade['symbol']}:{trade['direction']}:{trade['research_intent']}" for trade in ledger.data["trades"] if trade.get("research_intent")]}
