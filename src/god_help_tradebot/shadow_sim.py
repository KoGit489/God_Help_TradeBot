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
from .borrow_evidence import availability
from .config import BotConfig, regular_session_strategy
from .execution_evidence import fresh, observed_borrow, observed_quote, source_time
from .excursions import Excursions
from .exits import FALLBACK_STOP, FALLBACK_TARGET, MAX_QUOTE_AGE_SECONDS
from .monitor import MonitorLoop
from .paper import WEBULL_DEPTH_BASIS
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session

RULES = "parallel-one-share-v1"
SIDES = ("long", "short")
CONFIG = regular_session_strategy(BotConfig())
STRESS = ExecutionStress()
SLIP = Decimal(str(STRESS.slippage_bps)) / 10000
FEE = Decimal(str(STRESS.fee_per_share))
FALLBACK_EXITS = ("bracket", "legacy_bracket", "breakeven", "trailing", "stalled", "close_only")
LEGACY_FALLBACK_TARGET = Decimal("0.03")  # Fixed paired control on the same new signal.


def gave_back(row: dict) -> bool | None:
    """Did a covered path lose a positive executable mark after both legs' costs?"""
    marks = row.get("excursions") or {}
    if (row.get("status") != "closed" or row.get("path_gap") or row.get("impaired")
            or row.get("borrow") not in ("confirmed", "not_required")
            or marks.get("best_pct") is None or marks.get("max_gap_seconds", 31) > 30):
        return None
    sign = -1 if row["side"] == "short" else 1
    basis = Decimal(row["entry"])
    price = basis * (1 + sign * Decimal(str(marks["best_pct"])) / 100)
    best_net = sign * (price * (1 - sign * SLIP) - basis) - 2 * FEE
    return row["net_per_share"] <= 0 if best_net > 0 else None


def _number(value):
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 else None
    except InvalidOperation:
        return None


class Path:
    """One simulated share. A stop latches until there is a book to cross."""

    def __init__(self, candidate: dict, source: str, *, fallback_exit: str | None = None):
        self.start = source_time(candidate["time"]).astimezone(EASTERN)
        self.session = get_trading_session(self.start.date())
        if fallback_exit is not None and fallback_exit not in FALLBACK_EXITS:
            raise ValueError("unknown fallback comparison")
        self.policy = fallback_exit
        self.target_fraction = (LEGACY_FALLBACK_TARGET if self.policy == "legacy_bracket" else
                                FALLBACK_TARGET if self.policy else Decimal(str(CONFIG.target_pct)))
        self.anchor = None
        if self.policy and candidate.get("anchor") is not None:
            self.anchor = _number(candidate["anchor"])
            if not self.anchor:
                raise ValueError("invalid fallback price anchor")
        if not self.session or not self.session.market_open <= self.start < self.session.exit_time:
            raise ValueError("invalid candidate time")
        self.deadline = self.session.exit_time if self.policy else self.session.market_open + OPENING_WINDOW
        if self.start >= self.deadline:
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
        self.locate = self.triggered = self.amended = None
        self.held = self.post_stop = None
        self.instrument = candidate.get("short_evidence") if self.short else None
        if self.short:
            self.row["instrument_status"] = availability(self.instrument, candidate["symbol"], self.start)

    def _entry_over(self, now):
        return now >= self.deadline or self.policy and not fresh(self.start, now, MAX_QUOTE_AGE_SECONDS)

    def anchor_lost(self, q):
        return self.anchor is not None and (q.bid > self.anchor if self.short else q.ask < self.anchor)

    def _tighten(self, now, exit_side, crossed):
        """Research-only changes apply to subsequent observations, never the triggering book."""
        if self.sign * (crossed - self.entry) < self.entry * FALLBACK_TARGET / 2:
            return
        if self.policy == "breakeven":
            raw = (self.entry + self.sign * 2 * FEE) / (1 - self.sign * SLIP)
        else:
            raw = exit_side * (1 - self.sign * FALLBACK_STOP)
        stop = MonitorLoop._leg_price(raw, up=not self.short)
        if self.sign * (stop - self.stop) > 0 and self.sign * (exit_side - stop) > 0:
            self.stop, self.amended = stop, now
            self.row.update(amended_stop=str(stop), amended_at=now.isoformat())

    def observe(self, event: dict, *, _book=None) -> None:
        r = self.row
        if event.get("symbol") != r["symbol"] or r.get("anchor_lost") or ("exit" in r and (
                not self.post_stop or event.get("type") != "quote")):
            return
        now = source_time(event.get("time"))
        stamp = source_time(event.get("asof", event.get("time")))
        if self.policy and event.get("type") == "borrow":
            if (now and self.start <= now < self.deadline and self.short and not self.entry
                    and observed_borrow(event, now) is not None):
                self.locate = event
            return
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
            if (self.entry and not self.triggered and stamp > (self.amended or self.entered)
                    and self.policy != "close_only" and now < self.session.exit_time
                    and self.sign * (price - self.stop) <= 0):
                r["stop_pending"] = True
                self.triggered = now
            return
        if event["type"] != "quote" or self.last_book and stamp <= self.last_book:
            return
        q = _book
        if q is None:
            raw = {**event, "asof": stamp}
            if "last" not in raw:
                bid, ask = _number(raw.get("bid")), _number(raw.get("ask"))
                if not bid or not ask:
                    return
                raw.update(last=(bid + ask)/2, reference_price_basis=WEBULL_DEPTH_BASIS)
            q = observed_quote(raw, now)
        if q is None:
            return
        self.last_book = stamp
        if self.post_stop is not None:
            if now < self.session.exit_time:
                self.post_stop.mark(now, q, self.entry)
            return
        r["books"] += 1
        if self.entry is None:
            if self._entry_over(now):
                return
            if not all(CONFIG.accepts_price(float(x)) for x in (q.bid, q.ask, q.last)):
                return
            if self.anchor_lost(q):
                r["anchor_lost"] = True
                return
            if self.short:
                locate = observed_borrow(self.locate, now)
                if locate is None and self.locate is None:
                    profile = availability(self.instrument, r["symbol"], now)
                    if profile == "easy_to_borrow" and r["instrument_status"] == profile:
                        locate = True
                        r["borrow_basis"] = "dated_instrument_etb"
                    elif profile == "unavailable" and r["instrument_status"] == profile:
                        locate = False
                elif locate is not None:
                    r["borrow_basis"] = "observed_borrow"
                r["borrow"] = "confirmed" if locate else "denied" if locate is False else "unknown"
            self.entry = (q.bid if self.short else q.ask) * (1 + self.sign * SLIP)
            self.entered = self.previous = now
            self.held = Excursions(now, self.short)
            if self.policy != "close_only":
                target = self.target_fraction
                stop = FALLBACK_STOP if self.policy else Decimal(str(CONFIG.stop_pct))
                self.target = MonitorLoop._leg_price(self.entry * (1 + self.sign * target), up=not self.short)
                self.stop = MonitorLoop._leg_price(self.entry * (1 - self.sign * stop), up=not self.short)
                r.update(target=str(self.target), stop=str(self.stop))
            r.update(entry=str(self.entry), entry_time=now.isoformat(),
                     entry_wait_seconds=(now-self.start).total_seconds())
            return
        self.held.mark(now, q, self.entry)
        if stamp <= (self.amended or self.entered) or self.triggered and stamp < self.triggered:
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
        elif self.policy == "close_only":
            return
        elif self.sign * (trigger - self.stop) <= 0:
            reason = "stop"
        elif self.sign * (crossed - self.target) >= 0:
            reason, crossed = "target", self.target
        elif (self.policy == "stalled" and now - self.entered >= timedelta(minutes=30)
              and self.sign * (crossed - self.entry) <= 2 * FEE):
            reason = "stalled"
        else:
            if self.policy in ("trailing", "breakeven"):
                self._tighten(now, exit_side, crossed)
            return
        if reason == "stop" and now < self.session.exit_time:
            self.post_stop = Excursions(now, self.short)
        net = self.sign * (crossed - self.entry) - 2 * FEE
        r.update(exit=reason, exit_price=str(crossed), exit_time=now.isoformat(),
                 net_per_share=float(net), stop_pending=False)

    def result(self, asof: datetime) -> dict:
        r = dict(self.row)
        if self.held is not None:
            r["excursions"] = self.held.result(source_time(r.get("exit_time")) or min(asof, self.session.market_close))
        if self.post_stop is not None:
            observed = self.post_stop.result(min(asof, self.session.exit_time))
            observed["later_target_touch"] = bool(self.post_stop.count and self.sign * (
                self.entry * (1 + self.sign * self.post_stop.best / 100) - self.target) >= 0)
            observed["session_complete"] = asof >= self.session.exit_time and observed["max_gap_seconds"] <= 30
            r["post_stop"] = observed
        done = asof >= self.session.market_close
        if "exit" in r:
            r["status"] = "closed"
        elif self.entry:
            r["status"] = "unresolved" if done else "open"
        elif r.get("anchor_lost"):
            r["status"] = "anchor_lost"
        elif self._entry_over(asof):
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
