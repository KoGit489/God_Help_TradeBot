"""Independent one-share, paper-only counterfactuals. No broker or ledger dependency.

A quote is usable at its recorded arrival, never earlier. Delayed historical
feeds run on a separate clock in a separate simulation. All outputs are
diagnostic, including the hypothetical short when borrow cannot be proven.
"""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Iterable

from .backtest import ExecutionStress
from .config import BotConfig, regular_session_strategy
from .execution_evidence import fresh, observed_borrow, observed_quote, source_time
from .monitor import MonitorLoop
from .paper import WEBULL_DEPTH_BASIS
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session

RULES = "parallel-one-share-v1"
SIDES = ("long", "short")
CONFIG = regular_session_strategy(BotConfig())
STRESS = ExecutionStress()
SLIP = Decimal(str(STRESS.slippage_bps)) / 10000
FEE = Decimal(str(STRESS.fee_per_share))


def _number(value):
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 else None
    except InvalidOperation:
        return None


class Path:
    """One simulated share. A stop latches until there is a book to cross."""

    def __init__(self, candidate: dict, source: str):
        self.start = source_time(candidate["time"]).astimezone(EASTERN)
        self.session = get_trading_session(self.start.date())
        if not self.session or not self.session.market_open <= self.start < self.session.market_open + OPENING_WINDOW:
            raise ValueError("invalid candidate time")
        if candidate["side"] not in SIDES:
            raise ValueError("invalid candidate side")
        self.short = candidate["side"] == "short"
        self.sign = -1 if self.short else 1
        self.row = candidate_inputs(candidate)
        self.row.update(source=source, promotion_eligible=False, stop_pending=False,
                        borrow="unknown" if self.short else "not_required", books=0, trades=0,
                        max_book_gap_seconds=0.0)
        self.entry = self.last_book = self.last_arrival = self.last_trade = None
        self.locate = self.triggered = None

    def observe(self, event: dict) -> None:
        r = self.row
        if "exit" in r or event.get("symbol") != r["symbol"]:
            return
        now = source_time(event.get("time"))
        stamp = source_time(event.get("asof", event.get("time")))
        if (not now or not stamp or not self.start <= stamp <= now < self.session.market_close
                or not fresh(stamp, now, 30) or self.last_arrival and self.last_arrival > now
                or any(event.get(k, False) is not False for k in ("synthetic", "inferred"))):
            return
        self.last_arrival = now
        if event["type"] == "borrow":
            if self.short and self.entry is None:
                self.locate = event
            return
        if event["type"] == "trade":
            price = _number(event.get("price"))
            if not price or not _number(event.get("volume")):
                return
            if self.last_trade and stamp < self.last_trade:
                return
            self.last_trade = stamp
            r["trades"] += 1
            if (self.entry and not self.triggered and stamp > self.entered and now < self.session.exit_time
                    and self.sign * (price - self.stop) <= 0):
                r["stop_pending"] = True
                self.triggered = now
            return
        if event["type"] != "quote" or self.last_book and stamp <= self.last_book:
            return
        raw = {**event, "asof": stamp}
        if "last" not in raw:
            bid, ask = _number(raw.get("bid")), _number(raw.get("ask"))
            if not bid or not ask:
                return
            raw.update(last=(bid + ask)/2, reference_price_basis=WEBULL_DEPTH_BASIS)
        q = observed_quote(raw, now)
        if q is None:
            return
        r["books"] += 1
        self.last_book = stamp
        if self.entry is None:
            if now >= self.session.market_open + OPENING_WINDOW:
                return
            if not all(CONFIG.accepts_price(float(x)) for x in (q.bid, q.ask, q.last)):
                return
            if self.short:
                locate = observed_borrow(self.locate, now)
                r["borrow"] = "confirmed" if locate else "denied" if locate is False else "unknown"
            self.entry = (q.bid if self.short else q.ask) * (1 + self.sign * SLIP)
            self.entered = self.previous = now
            self.target = MonitorLoop._leg_price(self.entry * (1 + self.sign * Decimal(str(CONFIG.target_pct))),
                                                 up=not self.short)
            self.stop = MonitorLoop._leg_price(self.entry * (1 - self.sign * Decimal(str(CONFIG.stop_pct))),
                                               up=not self.short)
            r.update(entry=str(self.entry), entry_time=now.isoformat(), target=str(self.target), stop=str(self.stop),
                     entry_wait_seconds=(now-self.start).total_seconds())
            return
        if stamp <= self.entered or self.triggered and stamp < self.triggered:
            return
        r["max_book_gap_seconds"] = max(r["max_book_gap_seconds"], (now-self.previous).total_seconds())
        self.previous = now
        exit_side = q.ask if self.short else q.bid
        crossed = exit_side * (1 - self.sign * SLIP)
        trigger = exit_side if q.reference_price_basis == WEBULL_DEPTH_BASIS else q.last
        if r["stop_pending"]:
            reason = "stop"
        elif now >= self.session.exit_time:
            reason = "closing_minute"
        elif self.sign * (trigger - self.stop) <= 0:
            reason = "stop"
        elif self.sign * (crossed - self.target) >= 0:
            reason, crossed = "target", self.target
        else:
            return
        net = self.sign * (crossed - self.entry) - 2 * FEE
        r.update(exit=reason, exit_price=str(crossed), exit_time=now.isoformat(),
                 net_per_share=float(net), stop_pending=False)

    def result(self, asof: datetime) -> dict:
        r = dict(self.row)
        done = asof >= self.session.market_close
        if "exit" in r:
            r["status"] = "closed"
        elif self.entry:
            r["status"] = "unresolved" if done else "open"
        elif asof >= self.session.market_open + OPENING_WINDOW:
            r["status"] = "no_entry_book"
        else:
            r["status"] = "waiting"
        if self.entry and "exit" not in r:
            stale = (min(asof, self.session.market_close) - self.previous).total_seconds()
            r["max_book_gap_seconds"] = max(stale, r["max_book_gap_seconds"])
        r["path_gap"] = r["max_book_gap_seconds"] > 30 or r.get("entry_wait_seconds", 0) > 30
        return r


def candidate_inputs(row: dict) -> dict:
    """A tape reconstruction must never carry an earlier simulation's outcome."""
    return {k: row[k] for k in ("time", "observed_at", "symbol", "side", "profile", "rank", "main",
                                "features", "cohort", "reach_ready", "score", "watched", "first_seen",
                                "premarket_close", "previous_close", "prior_session_range", "premarket_range")
            if k in row}


def simulate(candidates: list[dict], events: Iterable[dict], asof: datetime, *, source: str) -> list[dict]:
    from collections import defaultdict
    positions = defaultdict(dict)
    for row in candidates:
        if source_time(row["time"]) > asof:
            continue
        side = positions[row["symbol"]]
        if row["side"] in side:
            raise ValueError("duplicate shadow candidate")
        side[row["side"]] = Path(row, source)
    for event in events:
        if (when := source_time(event.get("time"))) is None or when > asof:
            continue
        for position in positions.get(event.get("symbol"), {}).values():
            position.observe(event)
    return [position.result(asof) for group in positions.values() for position in group.values()]
