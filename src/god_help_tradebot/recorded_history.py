"""Recorded-data tier: the bot's own recorder files become verified, compact, replayable research days.

A recorder file (data/YYYY-MM-DD.jsonl) holds one JSON object per monitor poll. One live entry attempt writes three
lines in order: the candidate snapshots with placeholder quotes (T0), the confirmation reports (T1) and the
executable book of the symbol the bot chose (T2). A replay can only enter when those are a single step, so the
compactor rebuilds exactly that step; while a position is held the monitor writes one quote-only line per poll.
Everything a replay cannot use (placeholder quotes, candidates without an executable book, the overnight table)
is dropped and the minute bars the peak exit needs are pre-aggregated, so a recorded day of ~100 MB compacts to a
few MB that the replay streams. Bad lines are counted and dropped, never fatal.

The module also holds the pure helpers of the tier: the per-day index, the replay-result cache, window planning,
result aggregation and the seeded paired bootstrap. It must not import research.py.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import random
import time
from collections import Counter, deque
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import chain, groupby
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, BinaryIO, Callable, Iterable, Iterator, Mapping, Sequence

from .backtest import MinuteTape, _same_roster_chain, _snapshot_from
from .capture_health import impaired
from .config import STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .execution_evidence import ENTRY_CHAIN_SECONDS, entry_book_symbols, fresh, observed_quote, source_time
from .paper import WEBULL_DEPTH_BASIS
from .peakstudies import STUDY_RULES, clean_peak_input
from .schedule import EASTERN, REDUCED_WINDOW, get_trading_session, opening_entry, order_window_open, replay_calendar
from .selection_signals import completed_backfill, validate
from .state import replace_state_file

COMPACT_VERSION = 14
CAPTURE_BEFORE_OPEN = timedelta(minutes=60)
CAPTURE_AFTER_CLOSE = timedelta(minutes=5)
MAX_LINE_BYTES = 4 * 1024 * 1024
MAX_STREAM_BYTES = 48 * 1024**2
KEEP_CALENDAR_DAYS = 365  # allow 180 trading sessions plus the prospective shadow
MICROSECOND = timedelta(microseconds=1)
SNAPSHOT_FIELDS = (
    "symbol", "price", "change_percent", "volume", "average_volume", "bid", "ask", "day_low", "day_high",
    "live_quote_available", "overnight_price", "overnight_change_ratio", "overnight_volume", "extended_price",
    "extended_change_ratio", "extended_volume", "open_price", "previous_close", "gainer_rank", "loser_rank",
    "same_time_relative_volume", "market_relative_strength", "selection_history_days", "selection_asof",
    "selection_rules", "mover_rank_rules", "prior_session_range", "premarket_range", "reach_asof", "reach_rules",
    "benchmark_return_pct", "premarket_high_rejected", "premarket_low_rejected",
)
QUOTE_FIELDS = ("symbol", "bid", "ask", "last", "bid_volume", "ask_volume", "asof", "reference_price_basis")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
    replace_state_file(temporary, path)


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _clean_snapshot(raw: Any, observed: datetime, decision: datetime) -> dict[str, Any] | None:
    """The recorder's own snapshot fields when `_snapshot_from` accepts them and every number is finite."""
    if not isinstance(raw, dict):
        return None
    row = {key: raw[key] for key in SNAPSHOT_FIELDS if key in raw}
    if any(isinstance(value, float) and not math.isfinite(value) for value in row.values()):
        return None
    if not (_finite(row.get("price")) and row["price"] > 0):
        return None
    try:
        snapshot = _snapshot_from(row, when=observed)
        if decision != observed:
            validate(snapshot, decision)
    except Exception:
        return None
    return row


def _quote_problem(raw: Mapping[str, Any], when: datetime) -> str:
    """Why a recorded quote row is not an executable book (for the day's drop counters)."""
    if raw.get("reference_price_basis", "observed_trade") not in ("observed_trade", WEBULL_DEPTH_BASIS):
        return "non_trade_basis"
    stamp = source_time(raw.get("asof"))
    if stamp is None:
        return "quote_without_time"
    age = (when - stamp).total_seconds()
    if age < 0:
        return "future_quote"
    if age > 30:
        return "stale_quote"
    try:
        bid, ask, last = (Decimal(str(raw.get(key))) for key in ("bid", "ask", "last"))
    except (InvalidOperation, ValueError):
        return "bad_quote"
    if not all(value.is_finite() and value > 0 for value in (bid, ask, last)) or bid > ask:
        return "bad_quote"
    return "no_depth"


def _merge(target: dict[str, dict[str, Any]], more: Mapping[str, Mapping[str, Any]]) -> None:
    for symbol, directions in more.items():
        target.setdefault(symbol, {}).update(directions)


class _Group:
    """One replay step in the making: the lines of a single entry attempt, or a single hold-poll quote."""

    __slots__ = ("start", "time", "snapshots", "quotes", "confirmations", "selection_checks", "rejected_sizes",
                 "short_token", "decision_trace")

    def __init__(self, when: datetime, snapshots: list[Any], quotes: list[dict[str, Any]]) -> None:
        self.start = self.time = when
        self.snapshots = snapshots
        self.quotes = quotes
        self.confirmations: dict[str, dict[str, Any]] = {}
        self.selection_checks: dict[str, str] | None = None
        self.rejected_sizes: dict[str, int] = {}
        self.short_token: str | None = None
        self.decision_trace = None


class _DayBuilder:
    def __init__(self, day: date, out: Any, reach_source: Any = None) -> None:
        session = get_trading_session(day)
        self.day = day
        self.out = out
        self.reach_source = reach_source
        self.reach_memo: dict[tuple[str, datetime], dict[str, Any]] = {}
        self.feature_hash = hashlib.sha256()
        self.reach_counts: Counter[str] = Counter()
        self.low = None if session is None else session.market_open - CAPTURE_BEFORE_OPEN
        self.high = None if session is None else session.market_close + CAPTURE_AFTER_CLOSE
        self.drops: Counter[str] = Counter()
        self.lines = self.steps = self.quotes = self.bars = self.entry_steps = self.placeholders = 0
        self.band_entry_steps = 0
        self.entry_symbols: set[str] = set()
        self.band_decisions = self.share_refusals = self.extended_checks = 0
        self.entry_config = regular_session_strategy(BotConfig())
        self.symbols: set[str] = set()
        self.first: datetime | None = None
        self.last: datetime | None = None
        self.previous: datetime | None = None
        self.last_step: datetime | None = None
        self.previous_text: bytes | None = None
        self.group: _Group | None = None
        self.pending: dict[str, dict[str, Any]] = {}
        self.tapes: dict[str, MinuteTape] = {}
        self.emitted: dict[str, int] = {}
        self.books: dict[tuple[str, str], tuple[str, ...]] = {}
        self.peak_inputs: dict[str, dict[str, Any]] = {}
        self.peak_steps = 0
        self.peak_sources: Counter[str] = Counter()
        self.review_seed: dict[str, Any] | None = None
        self.seeded_start = False
        self.seed_epoch: str | None = None
        self.quality_rules: str | None = None
        self.selection_recorded = False
        self.borrow: dict[str, Any] = {}
        self.short_requests: dict[str, tuple[str, int]] = {}
        self.short_fills: dict[str, dict[str, Any]] = {}

    def drop(self, reason: str) -> None:
        self.drops[reason] += 1

    def feed(self, chunk: bytes | None) -> None:
        if chunk is None:
            self.lines += 1
            self.drop("oversized")
            return
        text = chunk.strip()
        if not text:
            return
        self.lines += 1
        if text == self.previous_text:
            self.drop("duplicate")
            return
        self.previous_text = text
        try:
            row = json.loads(text)
        except (ValueError, RecursionError):
            self.drop("unparseable")
            return
        self.observe(row)

    def observe(self, row: Any) -> None:
        if not isinstance(row, dict):
            self.drop("unparseable")
            return
        when = source_time(row.get("time"))
        if when is None:
            self.drop("bad_time")
            return
        when = when.astimezone(EASTERN)
        if when.date() != self.day:
            self.drop("wrong_day")
            return
        if self.low is None or not self.low <= when <= self.high:
            self.drop("outside_session")
            return
        if self.previous is not None and when < self.previous:
            self.drop("out_of_order")
            return
        self.previous = when
        if "short_fill" in row:
            fill = row["short_fill"]
            token = fill.get("token") if isinstance(fill, dict) else None
            request = self.short_requests.get(token) if isinstance(token, str) else None
            prior = self.short_fills.get(token) if request else None
            if (request is None or fill.get("symbol") != request[0] or type(fill.get("quantity")) is not int
                    or not (prior["quantity"] if prior else 0) < fill["quantity"] <= request[1]):
                self.drop("bad_short_fill")
            else:
                self.short_fills[token] = {"symbol": request[0], "quantity": fill["quantity"],
                                          "confirmed_at": when.isoformat()}
                if prior:
                    self.short_fills[token]["prior_fills"] = [
                        *prior.get("prior_fills", []),
                        {"quantity": prior["quantity"], "confirmed_at": prior["confirmed_at"]}]
            return
        snapshots = row.get("snapshots")
        quotes = row.get("quotes")
        confirmations = row.get("confirmations")
        snapshots = snapshots if isinstance(snapshots, list) else []
        quotes = [quote for quote in quotes if isinstance(quote, dict)] if isinstance(quotes, list) else []
        if self.group is not None and (snapshots or (quotes and (when - self.group.start).total_seconds() > ENTRY_CHAIN_SECONDS)):
            self._close()
        if isinstance(row.get("review_seed"), dict):
            self.review_seed = row["review_seed"]
        if isinstance(row.get("borrow"), dict):
            from .execution_evidence import observed_borrow
            for symbol, item in row["borrow"].items():
                if observed_borrow(item, when) is not None:
                    self.borrow[symbol] = item
                else:
                    self.drop("bad_borrow")
        for symbol, raw in (row.get("peak_inputs") or {}).items() if isinstance(row.get("peak_inputs"), dict) else ():
            peak = clean_peak_input(raw, when.timestamp())
            if peak is None:
                self.drop("bad_peak_input")
            else:
                prior = self.peak_inputs.get(symbol, {})
                self.peak_inputs[symbol] = {**(prior if prior.get("rules") == peak["rules"] else {}), **peak}
        if "selection_checks" in row:
            allocation = row.get("allocation_check") is True
            if allocation:
                self._close()
            group = _Group(when, [], []) if allocation else self.group
            checks = row["selection_checks"]
            sizes = row.get("rejected_sizes", {})
            if (group is None or (not allocation and not group.snapshots) or group.quotes or snapshots
                    or (when - group.start).total_seconds() > ENTRY_CHAIN_SECONDS
                    or not isinstance(sizes, dict) or any(not symbol or type(size) is not int or size <= 0
                                                         for symbol, size in sizes.items())
                    or not isinstance(checks, dict) or any(not symbol or value not in ("up", "down", "unknown", "no_book")
                                                           for symbol, value in checks.items())
                    or any(checks.get(q.get("symbol")) == "no_book" for q in quotes
                           if isinstance(q.get("symbol"), str))):
                self.drop("bad_selection_checks")
                return
            group.selection_checks = checks
            if "decision_trace" in row:
                from .decision_trace import DecisionTrace
                trace = DecisionTrace(row["decision_trace"], when, None if allocation else group.start,
                                      allocation=allocation, final_books=quotes)
                if trace.gaps:
                    self.drop("bad_decision_trace")
                    group.decision_trace = {}
                else:
                    group.decision_trace = row["decision_trace"]
            request = row.get("short_request")
            if isinstance(request, dict):
                token, symbol, quantity = request.get("token"), request.get("symbol"), request.get("quantity")
                if (isinstance(token, str) and token and token not in self.short_requests and isinstance(symbol, str)
                        and symbol and type(quantity) is int and quantity > 0):
                    self.short_requests[token] = symbol, quantity
                    group.short_token = token
                else:
                    self.drop("bad_short_request")
            group.rejected_sizes = sizes
            group.time = when
            group.quotes.extend(quotes)
            self.selection_recorded |= not allocation
            self.group = group
            self._close()
            return
        if snapshots:
            self._start(when, snapshots, quotes)
        elif quotes:
            self._quotes(when, quotes)
        if isinstance(confirmations, dict) and confirmations:
            self._confirm(when, confirmations)
        elif not snapshots and not quotes and not row.get("review_seed") and not row.get("borrow"):
            self.drop("empty")

    def finish(self) -> None:
        self._close()

    def _tape(self, symbol: str) -> MinuteTape:
        key = symbol.upper()
        tape = self.tapes.get(key)
        if tape is None:
            tape = self.tapes[key] = MinuteTape()
        return tape

    def _start(self, when: datetime, snapshots: list[Any], quotes: list[dict[str, Any]]) -> None:
        self._close()
        stamp = when.timestamp()
        for raw in snapshots:
            if not isinstance(raw, dict):
                continue
            symbol, price, volume = raw.get("symbol"), raw.get("price"), raw.get("volume")
            if isinstance(symbol, str) and symbol.strip() and _finite(price):
                self._tape(symbol).observe(stamp, float(price), float(volume) if _finite(volume) else None)
        real = [quote for quote in quotes if quote.get("asof") is not None]  # placeholders carry no timestamp
        self.placeholders += len(quotes) - len(real)
        self.group = _Group(when, snapshots, real)

    def _quotes(self, when: datetime, quotes: list[dict[str, Any]]) -> None:
        stamp = when.timestamp()
        for raw in quotes:
            symbol, last = raw.get("symbol"), raw.get("last")
            if (isinstance(symbol, str) and symbol.strip() and _finite(last)
                    and raw.get("reference_price_basis", "observed_trade") == "observed_trade"
                    and fresh(source_time(raw.get("asof")), when, 30)):
                self._tape(symbol).observe(stamp, float(last))  # hold polls carry no volume: price-only bars
        group = self.group
        if group is not None and not group.quotes and (when - group.start).total_seconds() <= ENTRY_CHAIN_SECONDS:
            # A live price check can precede its confirmation. Keep the pair together
            # until the next book or roster, using the later observation as decision time.
            group.quotes.extend(quotes)
            group.time = when
        else:
            self._close()
            self.group = _Group(when, [], quotes)
            self._close()

    def _confirm(self, when: datetime, raw: dict[str, Any]) -> None:
        clean: dict[str, dict[str, Any]] = {}
        for symbol, directions in raw.items():
            if not isinstance(symbol, str) or not symbol.strip() or not isinstance(directions, dict):
                self.drop("bad_confirmation")
                continue
            for direction, report in directions.items():
                stamp = source_time(report.get("asof")) if isinstance(report, dict) else None
                if (stamp is None or stamp > when or type(report.get("passed")) is not bool
                        or type(report.get("signals_present")) is not int or report["signals_present"] < 0
                        or not _finite(report.get("score")) or not isinstance(direction, str)):
                    self.drop("bad_confirmation")
                    continue
                clean.setdefault(symbol, {})[direction] = report
        if not clean:
            return
        group = self.group
        if group is not None and (when - group.start).total_seconds() <= ENTRY_CHAIN_SECONDS:
            _merge(group.confirmations, clean)
            group.time = when
        else:
            _merge(self.pending, clean)

    def _close(self) -> None:
        group, self.group = self.group, None
        if group is not None:
            self._emit(group)

    def _executable(self, raw: dict[str, Any], when: datetime) -> dict[str, Any] | None:
        try:
            quote = observed_quote(raw, when)
        except Exception:
            quote = None
        if quote is None:
            self.drop(_quote_problem(raw, when))
            return None
        values = tuple(str(raw.get(name)) for name in ("bid", "ask", "last", "bid_volume", "ask_volume")) + (
            quote.reference_price_basis,)
        if self.books.setdefault((quote.symbol, str(raw.get("asof"))), values) != values:
            self.drop("conflicting_quote")
            return None
        return {name: raw[name] for name in QUOTE_FIELDS if name in raw}

    def _reach(self, row: dict[str, Any], observed: datetime) -> None:
        """Recordings made before reach evidence existed get it from the archived bars that had completed by then."""
        if "reach_rules" in row:
            self.reach_counts["recorded" if row["reach_rules"] is not None else "unmeasured"] += 1
            return
        if self.reach_source is None:
            self.reach_counts["missing"] += 1
            return
        from .selection_signals import NO_REACH, reach_cutoff
        cutoff = reach_cutoff(observed)
        key = (str(row["symbol"]), cutoff or observed)
        found = self.reach_memo.get(key)
        if found is None:
            try:
                found = dict(self.reach_source.reach(key[0], observed)) if cutoff is not None else dict(NO_REACH)
            except Exception:
                found = dict(NO_REACH)
            self.reach_memo[key] = found
        if found["reach_rules"] is None:
            self.reach_counts["missing"] += 1
            return
        row.update(found)
        self.feature_hash.update(json.dumps([key[0], cutoff.isoformat(), found], sort_keys=True).encode())
        self.reach_counts["backfilled"] += 1

    def _emit(self, group: _Group) -> None:
        when = group.time
        if self.last_step is not None and when <= self.last_step:
            when = self.last_step + MICROSECOND
        quotes = [kept for raw in group.quotes if (kept := self._executable(raw, when)) is not None]
        if not quotes and group.selection_checks is None:
            _merge(self.pending, group.confirmations)
            return
        symbols = {quote["symbol"] for quote in quotes}
        rows: list[dict[str, Any]] = []
        invalid = 0
        # Only explicitly grouped scans have a reliable, distinct roster clock.
        # Keep the later time for book freshness, confirmation ages, fills and deadlines.
        grouped = group.selection_checks is not None and bool(group.snapshots)
        valid_chain = not grouped or _same_roster_chain(group.start, when)
        roster_time = group.start if grouped else when
        for raw in group.snapshots:
            symbol = raw.get("symbol") if isinstance(raw, dict) else None
            if isinstance(symbol, str) and all(row["symbol"] != symbol for row in rows):
                row = _clean_snapshot(raw, group.start, roster_time) if valid_chain else None
                if row is None:
                    self.drop("bad_snapshot")
                    invalid += 1
                else:
                    self._reach(row, group.start)
                    rows.append(row)
        minute = int(when.timestamp() // 60)
        bars: list[list[Any]] = []
        for symbol in sorted(symbols):
            tape = self.tapes.get(symbol.upper())
            if tape is None:
                continue
            for bar, known in tape.drain(self.emitted.get(symbol, -1), minute):
                bars.append([symbol, bar.minute, bar.open, bar.high, bar.low, bar.close, bar.volume if known else None])
                self.emitted[symbol] = bar.minute
        confirmations = {} if group.selection_checks is not None else {
            symbol: dict(directions) for symbol, directions in self.pending.items()}
        _merge(confirmations, group.confirmations)
        step: dict[str, Any] = {"time": when.isoformat(), "snapshots": rows, "quotes": quotes, "bars": bars}
        if group.selection_checks is not None:
            if rows and group.start != when:
                step["roster_observed_at"] = group.start.isoformat()
            step["selection_checks"] = group.selection_checks
            if group.decision_trace is not None:
                step["decision_trace"] = group.decision_trace
            step["rejected_sizes"] = group.rejected_sizes
            if group.short_token:
                step["short_token"] = group.short_token
            if not group.snapshots:
                step["allocation_check"] = True
        if self.review_seed is not None:
            step["review_seed"] = self.review_seed
        if self.borrow:
            from .execution_evidence import observed_borrow
            step["borrow"] = {symbol: item for symbol, item in self.borrow.items()
                              if observed_borrow(item, when) is not None}
        if invalid:
            step["invalid_entry_snapshots"] = invalid
        peak_inputs: dict[str, dict[str, Any]] = {}
        for symbol in sorted(symbols):
            item = self.peak_inputs.pop(symbol, None)
            if item is not None:
                if 0 <= when.timestamp() - item["asof"] <= 90:
                    peak_inputs[symbol] = item
                else:
                    self.drop("stale_peak_input")
        if peak_inputs:
            step["peak_inputs"] = peak_inputs
        if confirmations:
            step["confirmations"] = confirmations
        try:
            text = json.dumps(step, separators=(",", ":"), allow_nan=False)
        except ValueError:
            self.drop("unserializable")
            _merge(self.pending, group.confirmations)
            return
        self.out.write(text + "\n")
        if self.steps == 0:
            self.seeded_start = self.review_seed is not None
            self.quality_rules = (self.review_seed or {}).get("quality_rules")
            seed = (self.review_seed or {}).get("ledger")
            reviews = seed.get("daily_reviews") if isinstance(seed, dict) else None
            if isinstance(reviews, dict):
                self.seed_epoch = reviews.get("strategy")
        self.review_seed = None
        current = [item for item in peak_inputs.values() if item["rules"] == STUDY_RULES]
        if current:
            self.peak_steps += 1
            for item in current:
                self.peak_sources.update(item["context"].keys())
        self.pending = {}
        self.last_step = when
        self.first = self.first or when
        self.last = when
        self.steps += 1
        self.quotes += len(quotes)
        self.bars += len(bars)
        self.symbols.update(symbols)
        self.share_refusals += bool(group.rejected_sizes)
        if step.get("allocation_check") and quotes and opening_entry(when, reduced=True) and not opening_entry(when):
            self.extended_checks += 1
        if any(row["symbol"] in symbols for row in rows) and order_window_open(when):
            self.entry_steps += 1
            books = entry_book_symbols(rows, quotes, when, self.entry_config)
            if books:
                self.band_entry_steps += 1
                self.entry_symbols.update(books)
                self.band_decisions += group.selection_checks is not None
            if opening_entry(when):
                from .screen import rank_opening_profiles
                profiles = rank_opening_profiles([_snapshot_from(row, when=roster_time) for row in rows], self.entry_config)
                for side, direction in (("long", "bullish"), ("short", "bearish")):
                    contenders = {p.candidate.snapshot.symbol for p in profiles
                                  if (p.profile in ("fade", "loser")) == (side == "short")}
                    self.reach_counts[f"{side}_contenders"] += len(contenders)
                    self.reach_counts[f"{side}_with_book"] += len(contenders & books)
                    self.reach_counts[f"{side}_with_report"] += sum(
                        direction in confirmations.get(symbol, {}) for symbol in contenders & books)

    def summary(self) -> dict[str, Any]:
        return {"day": self.day.isoformat(), "lines": self.lines, "steps": self.steps, "quotes": self.quotes,
                "bars": self.bars, "entry_steps": self.entry_steps, "eligible": self.entry_steps > 0,
                "band_entry_steps": self.band_entry_steps, "seeded_start": self.seeded_start,
                "band_decisions": self.band_decisions, "share_refusal_steps": self.share_refusals,
                "extended_allocation_checks": self.extended_checks,
                "selection_recorded": self.selection_recorded, "seed_epoch": self.seed_epoch,
                "quality_rules": self.quality_rules,
                "symbols": sorted(self.symbols)[:40], "placeholders": self.placeholders,
                "first": self.first.isoformat() if self.first else None,
                "last": self.last.isoformat() if self.last else None, "drops": dict(self.drops),
                "peak_steps": self.peak_steps, "peak_source_polls": dict(self.peak_sources),
                "short_fills": self.short_fills, "reach_evidence": dict(self.reach_counts)}


def seeded_window(days: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Start with the first recording of this strategy when available. Keep every later gap."""
    from .candidate_quality import RULES as quality_rules
    # The new screen can intentionally skip even a sole recorded entry.
    # Freeze the start before the first decision, independent of any outcome.
    # Old days remain available for diagnostic replay and archive coverage.
    first = next((i for i, day in enumerate(days) if day.get("seeded_start")
                  and day.get("seed_epoch") == STRATEGY_EPOCH and day.get("quality_rules") == quality_rules), None)
    if first is not None:
        return days[first:]
    current = next((index for index, item in enumerate(days) if item.get("seed_epoch") == STRATEGY_EPOCH), None)
    if current is not None:
        return days[current:]
    first = next((index for index, item in enumerate(days) if item.get("seeded_start")
                  and item.get("selection_recorded")), None)
    if first is None:
        first = next((index for index, item in enumerate(days) if item.get("seeded_start")), 0)
    return days[first:]


def replay_days(days: list[dict[str, Any]], ranking_since: str | None = None) -> list[dict[str, Any]]:
    """Use one window for both reports and the experiment, including every gap after a change."""
    window = seeded_window(days[-180:])
    return [item for item in window if item["day"] > ranking_since] if ranking_since else window


def replay_coverage(days: list[dict[str, Any]]) -> dict[str, Any]:
    """Count actual books and decision inputs for the specified sessions, independently of bar studies."""
    reach: Counter[str] = Counter()
    for item in days:
        reach.update(item.get("reach_evidence") or {})
    return {"first_day": days[0]["day"] if days else None, "last_day": days[-1]["day"] if days else None,
            "quality_rules": days[0].get("quality_rules") if days else None,
            "completed_days": len(days), "eligible_days": sum(item["band_entry_steps"] > 0 for item in days),
            "reach_evidence": dict(reach),
            "entry_evidence": {
                "confirmed_short_orders": sum(len(item.get("short_fills", {})) for item in days),
                "seeded_decision_days": sum(bool(item["seeded_start"] and item["band_decisions"]) for item in days),
                "share_refusal_steps": sum(item["share_refusal_steps"] for item in days),
                "extended_allocation_checks": sum(item["extended_allocation_checks"] for item in days),
            }}


def _lines(handle: BinaryIO, digest: Any) -> Iterator[bytes | None]:
    """Raw lines (None for one over MAX_LINE_BYTES), hashing every byte read."""
    while True:
        chunk = handle.readline(MAX_LINE_BYTES + 1)
        if not chunk:
            return
        digest.update(chunk)
        if len(chunk) > MAX_LINE_BYTES and not chunk.endswith(b"\n"):
            while chunk and not chunk.endswith(b"\n"):
                chunk = handle.readline(1 << 20)
                digest.update(chunk)
            yield None
        else:
            yield chunk


def _stream_signature(raw: Path) -> list[int] | None:
    """Withdrawing the signature also invalidates any previously merged stream on a gap."""
    path = raw.parent / "shadow" / raw.name
    try:
        if (any(p.is_symlink() for p in (raw, raw.parent, path.parent, path))
                or not path.is_file() or not path.resolve().is_relative_to(raw.parent.resolve())
                or impaired(raw.parent, raw.stem)):
            return None
        stat = path.stat()
        if 0 < stat.st_size <= MAX_STREAM_BYTES:
            return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
    except (OSError, ValueError):
        pass
    return None


def _stream_books(handle: BinaryIO, builder: _DayBuilder, digest: Any) -> Iterator[tuple[datetime, dict]]:
    """Admit only observed closing-path depth, never decisions, simulated trades or delayed prints.

    Hold 30 seconds of receipts. A conflicting book with the same source time
    can no longer be fresh once that buffer expires. Primary recordings win ties.
    """
    session = get_trading_session(builder.day)
    assert session is not None
    cutoff = session.market_open + REDUCED_WINDOW
    primary = {(symbol, source_time(stamp)) for symbol, stamp in builder.books if symbol in builder.entry_symbols}
    pending: dict[tuple[str, datetime], dict | None] = {}
    queue: deque[tuple[datetime, tuple[str, datetime]]] = deque()
    last = cutoff
    newest = {}
    limit = timedelta(seconds=30)
    for chunk in _lines(handle, digest):
        if handle.tell() > MAX_STREAM_BYTES:
            raise ValueError("oversized stream")
        if not chunk or len(chunk) > 8192 or not chunk.endswith(b"\n"):
            continue
        try:
            row = json.loads(chunk)
            if (not isinstance(row, dict) or row.get("source") != "webull_sandbox_stream"
                    or row.get("promotion_eligible") is not False or row.get("delayed") is not False
                    or row.get("sampled", True) is not True
                    or set(row) - {"time", "source", "sampled", "promotion_eligible", "delayed", "quotes"}
                    or not isinstance(row.get("quotes"), list) or len(row["quotes"]) != 1):
                continue
            raw = row["quotes"][0]
            received = source_time(row["time"])
            if (received is None or not cutoff < received < session.market_close or not isinstance(raw, dict)
                    or set(raw) != set(QUOTE_FIELDS) or raw["symbol"] not in builder.entry_symbols
                    or raw["reference_price_basis"] != WEBULL_DEPTH_BASIS):
                continue
            quote = observed_quote(raw, received)
            if quote is None or quote.asof is None or quote.asof <= cutoff:
                continue
        except (KeyError, TypeError, ValueError, ArithmeticError, RecursionError):
            continue
        received = received.astimezone(EASTERN)
        if received < last:
            raise ValueError("out-of-order stream")
        last = received
        while queue and received - queue[0][0] > limit:
            stamp, key = queue.popleft()
            if (book := pending.pop(key)) is not None:
                yield stamp, book
        key = quote.symbol, quote.asof
        if key in primary:
            continue
        if key in pending:
            if raw != pending[key]:
                pending[key] = None
            continue
        if quote.asof <= newest.get(quote.symbol, cutoff):
            continue
        newest[quote.symbol] = quote.asof
        pending[key] = raw
        queue.append((received, key))
        if len(queue) > 1000:
            raise ValueError("excessive stream density")
    for stamp, key in queue:
        if (book := pending[key]) is not None:
            yield stamp, book


def _merge_stream(raw: Path, temporary: Path, builder: _DayBuilder, meta: dict) -> None:
    """Interleave independent quote-only polls after the primary decisions have been compacted."""
    signature = _stream_signature(raw)
    if not signature or raw.name != f"{builder.day}.jsonl":
        return
    meta["stream_signature"] = signature
    if not builder.entry_symbols:
        return
    path = raw.parent / "shadow" / raw.name
    merged = None
    digest = hashlib.sha256()
    digest.update(meta.get("feature_hash", "").encode())
    latest = None
    count = polls = 0
    try:
        with (path.open("rb") as extra, temporary.open("r", encoding="utf-8") as source,
              NamedTemporaryFile("w", dir=temporary.parent, delete=False, encoding="utf-8", newline="\n") as out):
            merged = Path(out.name)
            books = groupby(_stream_books(extra, builder, digest), key=lambda item: item[0])
            pending = next(books, None)
            # The primary poll owns an identical receipt timestamp. Never backdate or
            # advance a quote to manufacture an extra fill opportunity.
            for line in chain(source, [None]):
                when = datetime.fromisoformat(json.loads(line)["time"]) if line else None
                while pending is not None and (when is None or pending[0] <= when):
                    received, group = pending
                    if received != when:
                        # Quotes for different symbols can share a receipt time. At most
                        # one book per symbol reaches the simulator in that poll.
                        by_symbol = {book["symbol"]: book for _, book in group}
                        out.write(json.dumps({"time": received.isoformat(), "quotes": list(by_symbol.values()), "snapshots": [],
                                              "bars": []}, separators=(",", ":"), allow_nan=False) + "\n")
                        latest = received
                        count += len(by_symbol)
                        polls += 1
                    pending = next(books, None)
                if line:
                    out.write(line)
        if _stream_signature(raw) != signature:
            raise ValueError("changed stream")
        if count:
            replace_state_file(merged, temporary)
            meta["steps"] += polls
            meta["quotes"] += count
            meta["last"] = max(datetime.fromisoformat(meta["last"]), latest).isoformat()
        meta["stream_quotes"] = count
        meta["feature_hash"] = digest.hexdigest()
    except (ValueError, OSError):
        meta["drops"]["invalid_stream"] = 1
    finally:
        if merged is not None:
            merged.unlink(missing_ok=True)


@replay_calendar()
def compact_day(raw: Path, day: date, directory: Path, reach_source: Any = None) -> dict[str, Any]:
    """Stream one completed recorder file into `directory` and describe what was kept (never loads the file whole).

    `reach_source` (a `SelectionArchive`) backfills +30% reach evidence into rows recorded before it existed.
    """
    directory.mkdir(parents=True, exist_ok=True)
    temporary = directory / f"{day.isoformat()}.compacting"
    digest = hashlib.sha256()
    try:
        with Path(raw).open("rb") as source, temporary.open("w", encoding="utf-8", newline="\n") as out:
            builder = _DayBuilder(day, out, reach_source)
            for chunk in _lines(source, digest):
                builder.feed(chunk)
            builder.finish()
        meta = builder.summary()
        meta["hash"] = digest.hexdigest()
        if builder.reach_counts["backfilled"]:
            meta["feature_hash"] = builder.feature_hash.hexdigest()
        _merge_stream(Path(raw), temporary, builder, meta)
        tag = meta["hash"][:12] + meta.get("feature_hash", "")[:12]
        meta["compact"] = f"{day.isoformat()}-{tag}-c{COMPACT_VERSION}.jsonl"
        meta["compact_version"] = COMPACT_VERSION
        replace_state_file(temporary, directory / meta["compact"])
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return meta


def _with_short_outcome(row: dict[str, Any], fills: dict[str, Any]) -> dict[str, Any]:
    # An execution label specific to this submission, never an input to signal ranking or a general borrow flag.
    token = row.pop("short_token", None)
    if token and token in fills:
        row["short_outcome"] = fills[token]
    return row


def read_compact(path: Path, fills: dict[str, Any] | None = None) -> Iterator[dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8") as handle:
        for line in handle:
            if line.strip():
                yield _with_short_outcome(json.loads(line), fills or {})


def decision_timeline(rows: list[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Use the worker's roster boundaries for direct backtests of recorder output."""
    from io import StringIO

    if all("bars" in row for row in rows):
        yield from rows
        return
    def local_day(row: dict[str, Any]) -> date:
        when = source_time(row.get("time"))
        if when is None:
            raise ValueError("recording requires dated observations")
        return when.astimezone(EASTERN).date()

    for day, records in groupby(rows, key=local_day):
        with StringIO() as output:
            builder = _DayBuilder(day, output)
            for row in records:
                builder.observe(row)
            builder.finish()
            if builder.drops["bad_selection_checks"] or builder.drops["out_of_order"]:
                raise ValueError(f"invalid recorded selection boundary for {day}")
            output.seek(0)
            for line in output:
                yield _with_short_outcome(json.loads(line), builder.short_fills)


class RecordedStore:
    """Compact per-day copies of the completed recorder files plus an index of what each day contains."""

    def __init__(self, root: Path, live_data: Path) -> None:
        self.directory = Path(root) / "recorded"
        self.live_data = Path(live_data)
        self.bars = Path(root) / "webull" / "bars"
        self._reach_source: Any = None
        self._backfill_id: str | None = None
        self.index_path = self.directory / "index.json"
        loaded = _read_json(self.index_path)
        days = loaded.get("days") if isinstance(loaded, dict) else None
        self.days_index: dict[str, dict[str, Any]] = {
            key: value for key, value in (days or {}).items() if isinstance(value, dict) and "compact" in value}
        self.today: date | None = None

    def _save(self) -> None:
        _write_json(self.index_path, {"version": COMPACT_VERSION, "days": self.days_index})

    def _current(self, entry: dict[str, Any] | None, stat: os.stat_result, raw: Path) -> bool:
        return (entry is not None and entry.get("compact_version") == COMPACT_VERSION
                and entry.get("stream_signature") == _stream_signature(raw)
                and (entry.get("backfill_id") == self._backfill_id or not any(
                    entry.get("reach_evidence", {}).get(k) for k in ("missing", "backfilled")))
                and entry.get("raw_size") == stat.st_size and entry.get("raw_mtime_ns") == stat.st_mtime_ns
                and (self.directory / str(entry["compact"])).is_file())

    def refresh(self, today: date, *, deadline: float | None = None, clock: Callable[[], float] = time.monotonic,
                protect: Iterable[str] = ()) -> dict[str, Any]:
        """Compact every completed trading day not yet compacted (oldest first) until the deadline."""
        self.today = today
        # Only pre-range recordings can be enriched. A recorded "unmeasured"
        # observation stays unmeasured, even if the later download has bars.
        extra = completed_backfill(self.bars.parent)
        self._backfill_id = None
        self._reach_source = None
        if extra is not None:
            pages = hashlib.sha256()
            for path in sorted(extra.glob("*-M5/*.json.gz")):
                stat = path.stat()
                pages.update(f"{path.parent.name}/{path.name}:{stat.st_size}:{stat.st_mtime_ns};".encode())
            self._backfill_id = pages.hexdigest()
        raws: dict[str, Path] = {}
        if self.live_data.is_dir():
            for path in self.live_data.glob("*.jsonl"):
                try:
                    raws[date.fromisoformat(path.stem).isoformat()] = path
                except ValueError:
                    continue
        pending: list[str] = []
        compacted = 0
        partial = [key for key in raws if date.fromisoformat(key) >= today]
        for key in sorted(raws):
            day = date.fromisoformat(key)
            if (day >= today or get_trading_session(day) is None
                    or (day < today - timedelta(days=KEEP_CALENDAR_DAYS) and key not in protect)):
                continue
            stat = raws[key].stat()
            entry = self.days_index.get(key)
            if self._current(entry, stat, raws[key]):
                continue
            if deadline is not None and clock() >= deadline:
                pending.append(key)
                continue
            rolling = self.bars.with_name("forward-bars")
            if self._reach_source is None and (self.bars.is_dir() or rolling.is_dir() or extra is not None):
                from .selection_signals import SelectionArchive
                self._reach_source = SelectionArchive(self.bars, supplemental=rolling, backfill=extra)
            meta = compact_day(raws[key], day, self.directory, self._reach_source)
            meta["backfill_id"] = self._backfill_id
            meta["raw_size"], meta["raw_mtime_ns"] = stat.st_size, stat.st_mtime_ns
            if entry is not None and entry.get("compact") != meta["compact"]:
                (self.directory / str(entry["compact"])).unlink(missing_ok=True)
            self.days_index[key] = meta
            self._save()
            compacted += 1
        self._prune(today, set(protect))
        completed = self.days()
        archive = replay_coverage(completed)
        return {"raw_days": len(raws), "completed_days": len(completed), "compacted_now": compacted,
                "pending_compaction": pending, "partial_days": sorted(partial),
                "eligible_days": sum(bool(item["eligible"]) for item in completed),
                "band_eligible_days": archive["eligible_days"],
                "reach_evidence": archive["reach_evidence"], "entry_evidence": archive["entry_evidence"],
                "replay_window": replay_coverage(replay_days(completed))}

    def _prune(self, today: date, protect: set[str]) -> None:
        cutoff = today - timedelta(days=KEEP_CALENDAR_DAYS)
        changed = False
        for key in sorted(self.days_index):
            if date.fromisoformat(key) < cutoff and key not in protect:
                (self.directory / str(self.days_index.pop(key)["compact"])).unlink(missing_ok=True)
                changed = True
        referenced = {str(entry["compact"]) for entry in self.days_index.values()}
        if self.directory.is_dir():
            for path in self.directory.glob("*.jsonl"):
                if path.name not in referenced:
                    path.unlink(missing_ok=True)
        if changed:
            self._save()

    def days(self) -> list[dict[str, Any]]:
        """Compacted completed days, oldest first; each carries `fingerprint` (the raw file's sha256 prefix)."""
        found = []
        for key in sorted(self.days_index):
            if self.today is not None and date.fromisoformat(key) >= self.today:
                continue
            entry = self.days_index[key]
            if entry.get("stream_signature") and impaired(self.live_data, key):
                # A deadline may have deferred rebuilding the primary-only version.
                continue
            if entry.get("compact_version") == COMPACT_VERSION and (self.directory / str(entry["compact"])).is_file():
                from .logger_evidence import board_fingerprint
                board = board_fingerprint(self.live_data, key)
                fingerprint = str(entry.get("hash", ""))[:16]
                if entry.get("feature_hash"):
                    fingerprint = hashlib.sha256((fingerprint + entry["feature_hash"]).encode()).hexdigest()[:16]
                if board != "missing":
                    fingerprint = hashlib.sha256((fingerprint + board).encode()).hexdigest()[:16]
                found.append({**entry, "fingerprint": fingerprint, "board_fingerprint": board})
        return found

    def steps(self, day: str) -> Iterator[dict[str, Any]]:
        entry = self.days_index[day]
        if entry.get("stream_signature") and impaired(self.live_data, day):
            raise ValueError("interrupted recording requires primary-only compaction")
        return read_compact(self.directory / str(entry["compact"]), entry.get("short_fills"))


class ReplayCache:
    """Append-only JSONL of per-day replay results, keyed by everything that determines a replay."""

    def __init__(self, path: Path, tag: str) -> None:
        self.path = Path(path)
        self.tag = tag
        self.items: dict[str, dict[str, Any]] = {}
        self.dirty = False
        try:
            handle = self.path.open("r", encoding="utf-8")
        except OSError:
            return
        with handle:
            for line in handle:
                try:
                    entry = json.loads(line)
                except ValueError:
                    self.dirty = True  # a torn final line from an interrupted run
                    continue
                if isinstance(entry, dict) and entry.get("v") == tag and isinstance(entry.get("r"), dict):
                    self.items[str(entry["k"])] = entry
                else:
                    self.dirty = True

    @staticmethod
    def key(*parts: Any) -> str:
        return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:24]

    def get(self, key: str) -> dict[str, Any] | None:
        entry = self.items.get(key)
        return None if entry is None else entry["r"]

    def put(self, key: str, day: str, result: dict[str, Any]) -> None:
        entry = {"k": key, "day": day, "v": self.tag, "r": result}
        if self.dirty:
            self.rewrite(None)
        self.items[key] = entry
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def rewrite(self, days: set[str] | None) -> None:
        """Drop results of other rules and, when `days` is given, of days no longer in the store."""
        if days is not None:
            self.items = {key: entry for key, entry in self.items.items() if entry["day"] in days}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_name(self.path.name + ".tmp")
        temporary.write_text("".join(json.dumps(entry, separators=(",", ":")) + "\n" for entry in self.items.values()),
                             encoding="utf-8")
        replace_state_file(temporary, self.path)
        self.dirty = False


SUM_KEYS = ("trades", "net_pnl", "fees", "gross_pnl", "errors", "missing_signals", "fill_events", "wins",
            "exit_attempts", "on_time_exits", "traded_notional", "missed_exit_windows", "overnight_trades",
            "overnight_gross_pnl", "profit_reserve", "order_attempts", "peak_input_gaps", "truncated_peak_replay")


def combine_days(items: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, Any]:
    """Aggregate per-day replay results (oldest first) into one result the `acceptable` gate understands."""
    total: dict[str, Any] = {key: 0 for key in SUM_KEYS}
    drawdown = severity = 0.0
    exposed = False
    equity = peak = 1.0
    closed = 0.0
    weighted_rate = weighted_wins = 0.0
    keys: list[str] = []
    by_day: dict[str, dict[str, Any]] = {}
    limits: dict[str, dict[str, int]] = {}
    for day, result in items:
        for key in SUM_KEYS:
            total[key] += result.get(key, 0)
        trades = result.get("trades", 0)
        drawdown = max(drawdown, float(result.get("drawdown", 0.0)))
        severity = max(severity, float(result.get("loss_severity", 0.0)))
        exposed = exposed or bool(result.get("open_exposure"))
        weighted_rate += float(result.get("on_time_exit_rate", 0.0)) * trades
        weighted_wins += float(result.get("win_rate", 0.0)) * trades
        returns = result.get("trade_returns")
        if returns is None:
            closed = max(closed, float(result.get("closed_drawdown", 0.0)))
        else:
            for value in returns:
                equity *= 1 + value
                peak = max(peak, equity)
                closed = max(closed, (peak - equity) / peak)
        keys.extend(f"{day}:{key}" for key in result.get("trade_keys", []))
        by_day[day] = {"net_pnl": float(result.get("net_pnl", 0.0)), "trades": trades}
        for tier, counts in result.get("entry_limits", {}).items():
            into = limits.setdefault(tier, {})
            for name, count in counts.items():
                into[name] = into.get(name, 0) + count
    trades = total["trades"]
    attempts = total["exit_attempts"]
    have_attempts = all("exit_attempts" in result for _, result in items)
    have_wins = all("wins" in result for _, result in items)
    total.update(
        drawdown=drawdown, loss_severity=severity, open_exposure=exposed, closed_drawdown=closed,
        on_time_exit_rate=(total["on_time_exits"] / attempts if attempts else 0.0) if have_attempts
        else (weighted_rate / trades if trades else 0.0),
        win_rate=(total["wins"] / trades if trades else 0.0) if have_wins else (weighted_wins / trades if trades else 0.0),
        trade_keys=keys, by_day=by_day, entry_limits=limits)
    return total


def window_fingerprint(hashes: Mapping[str, str]) -> str:
    return hashlib.sha256(json.dumps(sorted(hashes.items())).encode()).hexdigest()[:24]


def plan_window(days: Sequence[tuple[str, int]], quotas: Mapping[str, int], *, folds: int = 3,
                after: str | None = None, max_training_days: int = 60,
                main_days: set[str] | None = None, min_main: int = 0) -> dict[str, Any]:
    """Split verified days (oldest first, as (day, baseline trades)) newest-first into holdout, folds and training.

    The holdout is the newest days holding `quotas["holdout"]` baseline trades and must lie strictly after `after`
    (the previous experiment's holdout end), each fold takes the next older days holding `quotas["validation"]`
    trades, and training takes up to `max_training_days` older days that must hold `quotas["training"]` trades.
    When the main tier is rare, extend each contiguous segment until its baseline also has a complete
    logger batch. Only counts matter here, never outcomes or candidate results.
    """
    ordered = list(days)
    cursor = len(ordered)
    required = {"holdout": quotas["holdout"], "validation": quotas["validation"], "folds": folds,
                "training": quotas["training"]}
    needed = quotas["holdout"] + folds * quotas["validation"] + quotas["training"]
    available = sum(count for _, count in ordered)
    plan: dict[str, Any] = {"ok": False, "holdout": [], "folds": [], "training": [], "required": required,
                            "trades": {"holdout": 0, "folds": [], "training": 0}, "reason": "",
                            "missing_trades": max(0, needed - available)}

    def take(need: int, floor: str | None) -> tuple[list[str], int, int]:
        nonlocal cursor
        picked: list[str] = []
        trades = 0
        mains = 0
        while cursor > 0 and (trades < need or mains < min_main):
            day, count = ordered[cursor - 1]
            if floor is not None and day <= floor:
                break
            cursor -= 1
            picked.insert(0, day)
            trades += count
            mains += int(main_days is not None and day in main_days)
        return picked, trades, mains

    holdout, trades, mains = take(quotas["holdout"], after)
    plan["trades"]["holdout"] = trades
    if mains < min_main:
        plan["reason"] = f"holdout has {mains} of {min_main} required main trades"
        plan["missing_main"] = min_main - mains
        return plan
    if trades < quotas["holdout"]:
        plan["missing_trades"] = max(plan["missing_trades"], quotas["holdout"] - trades)
        plan["reason"] = (f"the holdout needs {quotas['holdout']} baseline trades on days after the previous holdout"
                          f"{f' (ended {after})' if after else ''}; {trades} so far")
        return plan
    plan["holdout"] = holdout
    for index in range(folds):
        picked, trades, mains = take(quotas["validation"], None)
        plan["folds"].insert(0, picked)
        plan["trades"]["folds"].insert(0, trades)
        if mains < min_main:
            plan["reason"] = f"walk-forward fold {folds - index} has {mains} of {min_main} required main trades"
            plan["missing_main"] = min_main - mains
            return plan
        if trades < quotas["validation"]:
            plan["reason"] = (f"walk-forward fold {folds - index} needs {quotas['validation']} baseline trades; "
                              f"{trades} available")
            plan["folds"] = []
            return plan
    older = ordered[max(0, cursor - max_training_days):cursor]
    training = [day for day, _ in older]
    trades = sum(count for _, count in older)
    plan["trades"]["training"] = trades
    mains = len(set(training) & (main_days or set()))
    if mains < min_main:
        plan["reason"] = f"training has {mains} of {min_main} required main trades"
        plan["missing_main"] = min_main - mains
        return plan
    if trades < quotas["training"]:
        plan["reason"] = f"training needs {quotas['training']} baseline trades; {trades} available"
        return plan
    plan.update(ok=True, training=training, missing_trades=0)
    return plan


def paired_bootstrap(differences: Sequence[float], seed: str, resamples: int = 2000) -> dict[str, Any]:
    """Deterministic bootstrap of the mean paired difference (resampling whole days) with a 95% interval."""
    n = len(differences)
    mean = sum(differences) / n if n else 0.0
    if not n:
        return {"n": 0, "mean": 0.0, "lower": 0.0, "upper": 0.0, "resamples": 0}
    rng = random.Random(int(hashlib.sha256(seed.encode()).hexdigest()[:16], 16))
    means = sorted(sum(differences[int(rng.random() * n)] for _ in range(n)) / n for _ in range(resamples))
    return {"n": n, "mean": mean, "lower": means[int(0.025 * resamples)], "upper": means[int(0.975 * resamples) - 1],
            "resamples": resamples}
