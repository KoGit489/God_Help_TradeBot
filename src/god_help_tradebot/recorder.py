"""Session recorder: captures the bot's live decision data for later study.

Appends one JSON line per poll cycle to data/YYYY-MM-DD.jsonl with the time,
the candidate snapshots the loop saw, and the quotes in play. Those files feed
the weekly study and the backtest harness — same data the bot decided on.
"""

from __future__ import annotations

import json
import copy
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

from .catalysts import recorded_tags
from .paper import OrderSide, OrderStatus, PaperOrder, Quote
from .schedule import REDUCED_WINDOW, get_trading_session
from .screen import MarketSnapshot

DEFAULT_DATA_DIR = Path("data")


class SessionRecorder:
    """Append-only recorder writing one JSONL step per poll cycle."""

    def __init__(self, data_dir: str | Path = DEFAULT_DATA_DIR) -> None:
        self.data_dir = Path(data_dir)
        self._peak_bars: dict[str, Any] = {}
        self._seed_day = None
        self.watched: dict[str, None] = {}
        self._watch_day = None
        self._watch_at: datetime | None = None
        self._last_book: dict[str, datetime] = {}
        self._warning_at: datetime | None = None
        self._short_requests: dict[int, str] = {}
        self._allocation_context = None
        # Attached only by the paper runner. Historical replay never starts a stream.
        self.shadow = None

    def _path_for(self, when: datetime) -> Path:
        return self.data_dir / f"{when.date().isoformat()}.jsonl"

    def allocation_nominees(self, when: datetime, symbol: str) -> tuple[str, ...]:
        prior = self._allocation_context
        if prior is None or not prior.eligible(when, symbol):
            return ()
        return tuple(name for name, _ in prior.nominees)

    def record_selection(self, when: datetime, quotes: list[Quote], checks: dict[str, str],
                         rejected_sizes: dict[str, int], *, allocation: bool = False,
                         submitted: PaperOrder | None = None, borrow_denied: set[str] | None = None,
                         decision_trace: dict | None = None) -> None:
        """Close the current roster with the books and symbol trends actually consulted."""
        row = {"time": when.isoformat(), "quotes": [self._quote_to_dict(q) for q in quotes],
               "selection_checks": checks, "rejected_sizes": rejected_sizes, "allocation_check": allocation}
        if decision_trace is not None:
            row["decision_trace"] = decision_trace
        # A last allocation check can conclude that there is no deployable
        # balance. Retain its independent books even when no new order follows.
        alternatives = []
        prior = self._allocation_context if allocation else None
        self._allocation_context = None
        if decision_trace and (prior or not allocation and submitted is not None and decision_trace.get("entry")):
            from . import ranking_books
            try:
                if not allocation:
                    alternatives = list(ranking_books.nominees(decision_trace))
                captured = ranking_books.capture(decision_trace, when, getattr(self.shadow, "execution_tape", None),
                                                 allocation_context=prior)
                if captured:
                    self._allocation_context = ranking_books.next_allocation(decision_trace, captured, when, prior)
                    row["decision_trace"] = dict(decision_trace, ranking_books=captured)
            except ranking_books.ERRORS:
                pass  # The original entry record remains authoritative.
        if submitted is not None:
            # Allocation chunks must not displace the original two watches.
            self._watch_day = when.date()
            order = dict.fromkeys([submitted.symbol, *alternatives, *self.watched])
            self.watched = dict.fromkeys(list(order)[:3])
            if submitted.side is OrderSide.SHORT:
                # A successful HTTP submission alone is not a borrow decision. Join only to a later priced fill.
                token = self._short_requests[submitted.order_id] = uuid4().hex
                row["short_request"] = {"token": token, "symbol": submitted.symbol, "quantity": submitted.quantity}
        if borrow_denied:
            row["borrow"] = {symbol: {"shortable": False, "asof": when.isoformat(),
                                      "source": "webull_sandbox_borrow_denial"} for symbol in sorted(borrow_denied)}
            self._shadow_borrow(when, row["borrow"])
        # Descriptive stock flags must not replace an order's actual fill limits in replay.
        if self.shadow is not None and hasattr(self.shadow, "short_evidence"):
            try:
                evidence = self.shadow.short_evidence(when, [q.symbol for q in quotes])
                if evidence:
                    row["short_evidence"] = evidence
            except Exception as error:
                import logging
                logging.getLogger("god_help_tradebot").warning("[shadow_gap] stock profiles: %s", type(error).__name__)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._path_for(when).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, allow_nan=False) + "\n")
        for quote in quotes:
            if quote.asof is not None and quote.asof.tzinfo is not None:
                self._last_book[quote.symbol] = quote.asof

    def _shadow_borrow(self, when: datetime, borrow: dict) -> None:
        shadow = getattr(self, "shadow", None)
        if shadow is not None and hasattr(shadow, "books"):
            try:
                shadow.books(when, [], borrow=borrow)
            except Exception as error:
                import logging
                logging.getLogger("god_help_tradebot").warning("[shadow_gap] borrow: %s", type(error).__name__)

    def record_short_fill(self, when: datetime, order: PaperOrder) -> None:
        """Record an execution outcome, without persisting broker account or order identifiers."""
        token = self._short_requests.get(order.order_id)
        filled = order.filled_quantity or (order.quantity if order.status is OrderStatus.FILLED else 0)
        if (not token or order.side is not OrderSide.SHORT or not 0 < filled <= order.quantity
                or order.fill_price is None or not order.fill_price.is_finite() or order.fill_price <= 0):
            return
        row = {"time": when.isoformat(), "short_fill": {"token": token, "symbol": order.symbol, "quantity": filled}}
        with self._path_for(when).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row, allow_nan=False) + "\n")
        if order.status is not OrderStatus.OPEN:
            self._short_requests.pop(order.order_id, None)

    def record_step(
        self,
        when: datetime,
        snapshots: list[MarketSnapshot],
        quotes: list[Quote],
        overnight: dict[str, bool] | None = None,
        peak_inputs: dict[str, Any] | None = None,
    ) -> None:
        """Append one cycle's data to that day's timeline file."""
        if not snapshots and not quotes:
            return
        if self._watch_day != when.date():
            self.watched.clear()
            self._short_requests.clear()
            self._last_book.clear()
            self._watch_day = when.date()
        for quote in quotes:
            if quote.asof is not None and quote.asof.tzinfo is not None:
                self._last_book[quote.symbol] = quote.asof
        session = get_trading_session(when.date())
        if session is not None and session.market_open <= when < session.market_close:
            for snapshot in snapshots:
                if len(self.watched) < 3:
                    self.watched.setdefault(snapshot.symbol, None)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        step: dict[str, Any] = {
            "time": when.isoformat(),
            "snapshots": [self._snapshot_to_dict(s) for s in snapshots],
            "quotes": [self._quote_to_dict(q) for q in quotes],
        }
        if overnight:
            # Webull overnight (20:00-04:00) eligibility, replayed by the research worker.
            step["overnight"] = {symbol: value is True for symbol, value in overnight.items()}
        if peak_inputs:
            step["peak_inputs"] = {}
            for symbol, raw in peak_inputs.items():
                row = dict(raw)
                bars = row.get("bars")
                if self._peak_bars.get(symbol) == bars:
                    row.pop("bars", None)
                step["peak_inputs"][symbol] = row
        with self._path_for(when).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(step, allow_nan=False) + "\n")
        for symbol, raw in (peak_inputs or {}).items():
            self._peak_bars[symbol] = raw.get("bars")

    def record_review_seed(self, when: datetime, ledger: Any, min_confirmation: float) -> None:
        from .candidate_quality import RULES as quality_rules
        if self._seed_day == when.date():
            return
        seed = copy.deepcopy(ledger.data)
        # Derived reports and old entry explanations are never decision inputs.
        seed.pop("rolling_reviews", None)
        seed.update(account_id="isolated-research", active={}, orders={}, fills={}, allocation=None,
                    submission_uncertain=None, paused=False)
        for trade in seed.get("trades", ()):
            trade.pop("entry_signals", None)
            trade.pop("allocation_budget_usd", None)
            trade.pop("allocation_stop_reason", None)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._path_for(when).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"time": when.isoformat(),
                                     "review_seed": {"ledger": seed, "min_confirmation": min_confirmation,
                                                     "quality_rules": quality_rules}},
                                    allow_nan=False) + "\n")
        self._seed_day = when.date()

    def _stream_books(self, symbols, when, session):
        """Copy only fresh, already received, unambiguous sandbox depth. Never wait on the writer."""
        from .execution_evidence import fresh, observed_quote
        from .ranking_books import STREAM

        tape = getattr(self.shadow, "execution_tape", None)
        if tape is None or tape.session != session or not tape.lock.acquire(blocking=False):
            return []
        try:
            histories = {symbol: tuple(tape.recent.get(symbol, ())) for symbol in symbols}
        finally:
            tape.lock.release()
        result = []
        for symbol, history in histories.items():
            available = [(stamp, book) for stamp, received, source, book in history
                         if source == STREAM and session.market_open <= stamp <= received <= when
                         and fresh(stamp, when, 12)]
            if not available:
                continue
            stamp, book = max(available, key=lambda item: item[0])
            if any(other != book for at, other in available if at == stamp):
                continue
            quote = observed_quote(book, when)
            if quote and quote.symbol == symbol and quote.asof == stamp:
                result.append(quote)
        return result

    def follow_candidates(self, broker: Any, when: datetime, now_provider: Any = None, *, stream_only=False) -> None:
        """Follow three observed alternatives after protection without blocking critical order windows."""
        from .execution_evidence import executable

        session = get_trading_session(when.date())
        if (session is None or not session.market_open <= when <= session.market_close
                or self._watch_day != when.date() or not self.watched
                or self._watch_at is not None and (when - self._watch_at).total_seconds() < 10):
            return
        self._watch_at = when
        due = [symbol for symbol in self.watched if symbol not in self._last_book
               or not 0 <= (when - self._last_book[symbol]).total_seconds() < 8]
        quotes = self._stream_books(due, when, session) if stream_only else []
        if not stream_only:
            reserve = 12 if when < session.market_open + REDUCED_WINDOW else 6
            for symbol in due:
                if hasattr(broker, "depth_available") and not broker.depth_available(reserve=reserve):
                    break
                quote = broker.get_execution_quote(symbol)
                if quote is not None and quote.symbol == symbol:
                    quotes.append(quote)
        observed_at = now_provider() if now_provider is not None else when
        observed = [quote for quote in quotes if executable(quote, observed_at)
                    and session.market_open <= quote.asof < session.market_close
                    and quote.asof > self._last_book.get(quote.symbol, session.market_open - timedelta(microseconds=1))]
        self.record_step(observed_at, [], observed)
        if (len(observed) < len(due)
                and (self._warning_at is None or (when - self._warning_at).total_seconds() >= 60)):
            self._warning_at = when
            import logging
            logging.getLogger("god_help_tradebot").warning(
                "[research_capture_gap] executable candidate paths=%s/%s; missing books cannot support promotion",
                len(observed), len(due))

    @staticmethod
    def _snapshot_to_dict(snapshot: MarketSnapshot) -> dict[str, Any]:
        return {
            "symbol": snapshot.symbol,
            "price": snapshot.price,
            "change_percent": snapshot.change_percent,
            "volume": snapshot.volume,
            "average_volume": snapshot.average_volume,
            "bid": snapshot.bid,
            "ask": snapshot.ask,
            "day_low": snapshot.day_low,
            "day_high": snapshot.day_high,
            "live_quote_available": snapshot.live_quote_available,
            **({"discovery_sources": list(snapshot.discovery_sources)}
               if getattr(snapshot, "discovery_sources", ()) else {}),
            "overnight_price": snapshot.overnight_price,
            "overnight_change_ratio": snapshot.overnight_change_ratio,
            "overnight_volume": snapshot.overnight_volume,
            "extended_price": snapshot.extended_price,
            "extended_change_ratio": snapshot.extended_change_ratio,
            "extended_volume": snapshot.extended_volume,
            "open_price": snapshot.open_price,
            "previous_close": snapshot.previous_close,
            "gainer_rank": snapshot.gainer_rank,
            "loser_rank": snapshot.loser_rank,
            "mover_rank_rules": snapshot.mover_rank_rules,
            "same_time_relative_volume": snapshot.same_time_relative_volume,
            "market_relative_strength": snapshot.market_relative_strength,
            # Omit absent optional fields on large scans. Keep False for a
            # held break distinct from no verified test.
            **{key: value for key in ("benchmark_return_pct", "premarket_high_rejected", "premarket_low_rejected")
               if (value := getattr(snapshot, key)) is not None},
            "selection_history_days": snapshot.selection_history_days,
            "selection_asof": snapshot.selection_asof,
            "selection_rules": snapshot.selection_rules,
            "prior_session_range": snapshot.prior_session_range,
            "premarket_range": snapshot.premarket_range,
            "reach_asof": snapshot.reach_asof,
            "reach_rules": snapshot.reach_rules,
        }

    @staticmethod
    def _quote_to_dict(quote: Quote) -> dict[str, Any]:
        return {
            "symbol": quote.symbol,
            "bid": float(quote.bid),
            "ask": float(quote.ask),
            "last": float(quote.last),
            "bid_volume": str(quote.bid_volume) if quote.bid_volume is not None else None,
            "ask_volume": str(quote.ask_volume) if quote.ask_volume is not None else None,
            "asof": quote.asof.isoformat() if quote.asof is not None else None,
            "reference_price_basis": quote.reference_price_basis,
        }

    def record_confirmation(self, when: datetime, symbol: str, direction: str, report: Any) -> None:
        fields = ("score", "passed", "signals_present", "large_flow_ratio", "analyst_buy_ratio", "analyst_sell_ratio", "net_capital_flow",
                  "news_score", "news_article_count", "pattern_score", "pattern_name", "orderflow_score",
                  "market_score", "market_article_count", "market_tape", "threshold", "base_threshold", "signal_profile")
        observed = {name: getattr(report, name) for name in fields if hasattr(report, name)}
        if tags := recorded_tags(getattr(report, "catalysts", ()), symbol, when):
            observed["catalysts"] = tags
        observed["asof"] = when.isoformat()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        with self._path_for(when).open("a", encoding="utf-8") as handle:
            handle.write(json.dumps({"time": when.isoformat(), "confirmations": {symbol: {direction: observed}}}, allow_nan=False) + "\n")


def load_recorded_day(path: str | Path) -> list[dict[str, Any]]:
    """Load a recorded day file (JSONL, one step per line) into a backtest timeline."""
    steps: list[dict[str, Any]] = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            steps.append(json.loads(line))
    return steps


def list_recorded_days(data_dir: str | Path = DEFAULT_DATA_DIR) -> list[Path]:
    """All recorded day files, oldest first."""
    directory = Path(data_dir)
    if not directory.exists():
        return []
    return sorted(directory.glob("*.jsonl"))


__all__ = ["SessionRecorder", "DEFAULT_DATA_DIR", "list_recorded_days", "load_recorded_day"]
