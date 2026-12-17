"""Offline diagnostic of the opening range filter, independent of selection and fills.

Run from the checkout with python -B scripts/audit_reach.py [research/webull/bars].
Each observation is one symbol-day. OHLC touches are not executable prices.
"""
from __future__ import annotations

from array import array
from bisect import bisect_left
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from functools import cache
from math import isfinite
from pathlib import Path
from typing import NamedTuple

from .config import BotConfig, regular_session_strategy
from .schedule import EASTERN, get_trading_session
from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
from .selection_signals import INTERVAL, REACH_MIN_SESSION_FRACTION, REACH_RULES, SelectionArchive


@cache
def _bounds(day: date):
    session = get_trading_session(day)
    if session is None:
        return None
    previous = day - timedelta(days=1)
    while (prior := get_trading_session(previous)) is None:
        previous -= timedelta(days=1)
    # The final M5 candle spans the scheduled exit, so its high/low are unusable.
    return session.market_open, session.market_close - INTERVAL, prior.market_close - INTERVAL


def _prints(times: array, values: array, start: datetime, end: datetime):
    """Return sorted unique valid positive-volume M5 prints in [start, end)."""
    rows = {}
    conflicts = set()
    for i in range(bisect_left(times, start.timestamp()), bisect_left(times, end.timestamp())):
        stamp = times[i]
        if stamp % 300:
            continue
        opening, high, low, close, volume = row = tuple(values[5*i:5*i+5])
        if (not all(map(isfinite, row)) or volume < 0 or not 0 < low <= opening <= high
                or not low <= close <= high):
            continue
        if stamp in rows and rows[stamp] != row:
            conflicts.add(stamp)
        rows[stamp] = row
    return {t: row for t, row in rows.items() if t not in conflicts and row[4] > 0}


def _outcome(rows: dict, opening: float, config: BotConfig, *, short: bool = False) -> str:
    def price(fraction: float) -> float:
        raw = Decimal(str(opening)) * (1 + Decimal(str(fraction)))
        return float(raw.quantize(Decimal("0.01" if raw >= 1 else "0.0001"), rounding=ROUND_FLOOR if short else ROUND_CEILING))

    sign = -1 if short else 1
    target, stop = price(sign * config.target_pct), price(-sign * config.stop_pct)
    for _, high, low, _, _ in rows.values():
        stopped = high >= stop if short else low <= stop
        reached = low <= target if short else high >= target
        if stopped:
            return "ambiguous_stop" if reached else "stop"
        if reached:
            return "target"
    return "neither"


SIDES = ("long", "short")
STUDY_VERSION = 2


class _Observation(NamedTuple):
    day: str
    symbol: str
    outcome: str
    complete: bool
    gated: bool
    later: bool
    continuation: bool | None


def _summary(rows: list[_Observation], *, distinct: bool = False) -> dict:
    counts = Counter(r.outcome for r in rows)
    result = dict(symbol_days=len(rows), days=len({r.day for r in rows}), targets=counts["target"],
                  stops=counts["stop"] + counts["ambiguous_stop"], ambiguous_stops=counts["ambiguous_stop"],
                  neither=counts["neither"], target_rate=counts["target"] / len(rows) if rows else None)
    if distinct:
        result["distinct_symbols"] = len({r.symbol for r in rows})
    return result


def _compare(rows: list[_Observation]) -> dict:
    """Use fixed calendar quarters. The observations can share both symbols and market days."""
    cohorts = {"baseline": rows, "gated": [r for r in rows if r.gated]}
    quarters = defaultdict(list)
    for row in rows:
        quarters[f"{row.day[:4]}-Q{1 + (int(row.day[5:7]) - 1) // 3}"].append(row)
    def continuation(group: list[_Observation]) -> dict:
        # Compare on the same measurable set. No trade in the last candle = unknown.
        eligible = [r for r in group if r.gated and r.continuation is not None]
        subset = [r for r in eligible if r.continuation]
        return {"measured": _summary(eligible, distinct=True), "aligned": _summary(subset, distinct=True),
                "other": _summary([r for r in eligible if not r.continuation], distinct=True),
                "missing_final_premarket": sum(r.gated and r.continuation is None for r in group)}
    return {
        "first_day": min((r.day for r in rows), default=None),
        "last_day": max((r.day for r in rows), default=None),
        **{k: _summary(v) for k, v in cohorts.items()},
        "distinct_symbols": {k: len({r.symbol for r in v}) for k, v in cohorts.items()},
        "complete_paths": {k: _summary([r for r in v if r.complete], distinct=True) for k, v in cohorts.items()},
        "premarket_continuation": continuation(rows),
        "continuation_by_quarter": {q: continuation(v) for q, v in sorted(quarters.items())},
        "quarters": {q: {"baseline": _summary(v, distinct=True),
                         "gated": _summary([r for r in v if r.gated], distinct=True)}
                     for q, v in sorted(quarters.items())},
    }


def _report(side: str, rows: list[_Observation], coverage: Counter, partial: dict | None) -> dict:
    short = side == "short"
    comparison = "below" if short else "above"
    report = {
        "version": STUDY_VERSION, "rules": REACH_RULES, "side": side, "promotion_eligible": False,
        "sample": f"In-band open {comparison} preceding session's final M5 close, 09:30 ET. "
                  "No signal ranking, borrow or fills. Gap direction does not identify intraday reversals.",
        "price_multiple": {"target": 0.70 if short else 1.30, "stop": 1.10 if short else 0.90},
        "hypothesis": "Among range-qualified opens, test the existing outer-quarter continuation idea "
                      "using the 09:25 ET premarket candle close within the premarket high-low range. "
                      "Long uses the top quarter and short the bottom quarter. No fitted cutoffs.",
        "method": "Count both touches as a stop. Omit the M5 bar spanning the closing-minute exit. "
                  "Require at least 60/77 of session prints. Gaps may hide earlier touches. "
                  "The full archive includes dates before ticker discovery and is subject to selection bias.",
        "coverage": dict(coverage),
        **_compare(rows),
        "after_first_seen": {
            "method": "Descriptive subset restricted to sessions strictly after the first archived sighting "
                      "of each ticker. Unknown discovery dates are excluded. Repeated observations can share "
                      "a ticker or market day. This subset cannot count as prospective promotion evidence.",
            **_compare([row for row in rows if row.later]),
        },
    }
    if partial is not None:
        # Compact JSON-safe rows allow the merger to count distinct days across tickers exactly.
        report["_partial"] = {**partial, "rows": [list(row) for row in rows]}
    return report


def audit_both(bars: Path, start: date = date.min, end: date = date.max, *,
               supplemental: Path | None = None, backfill: Path | None = None,
               tracking: Path | None = None,
               symbols: Iterable[str] | None = None, first_seen: Mapping[str, str] | None = None) -> dict:
    """Read both gap directions in one pass. Explicit symbol batches are suitable for merge_reports."""
    if start > end:
        raise ValueError("Invalid audit dates")
    roots = [root for root in (bars, supplemental, backfill, tracking) if root is not None]
    partial = None
    if symbols is None:
        names = sorted({d.name[:-3] for root in roots for d in root.glob("*-M5") if d.is_dir()})
        if not names:
            raise ValueError(f"No *-M5 symbol directories found in {bars}")
    else:
        names = sorted(set(symbols))
        partial = {"symbols": names, "start": start.isoformat(), "end": end.isoformat()}
    archive = SelectionArchive(bars, supplemental=supplemental, backfill=backfill, tracking=tracking)
    config = regular_session_strategy(BotConfig())
    coverage = {side: Counter() for side in SIDES}
    observations: dict[str, list[_Observation]] = {side: [] for side in SIDES}
    common = Counter(symbols=0)
    for symbol in names:
        times, values = archive._load(symbol)
        if not len(times) and not any((root / f"{symbol}-M5").is_dir() for root in roots):
            continue
        common["symbols"] += 1
        seen = (first_seen or {}).get(symbol)
        observed = date.fromisoformat(seen) if seen else None
        if observed is not None:
            common["symbols_with_first_seen"] += 1
        i = 0
        while i < len(times):
            local = datetime.fromtimestamp(times[i], EASTERN)
            day = local.date()
            if day > end:
                break
            midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
            i = bisect_left(times, (midnight + timedelta(days=1)).timestamp(), lo=i + 1)
            if day < start or (bounds := _bounds(day)) is None:
                continue
            bell, cutoff, prior = bounds
            opening = _prints(times, values, bell, bell + INTERVAL).get(bell.timestamp())
            if not opening or not config.accepts_price(opening[0]):
                continue
            common["in_band_opens"] += 1
            close = _prints(times, values, prior, prior + INTERVAL).get(prior.timestamp())
            if not close:
                common["missing_prior_close"] += 1
                continue
            if opening[0] == close[3]:
                common["flat_opens"] += 1
                continue
            side = "short" if opening[0] < close[3] else "long"
            counts = coverage[side]
            rows = _prints(times, values, bell, cutoff)
            expected = (cutoff - bell) / INTERVAL
            if len(rows) < expected * REACH_MIN_SESSION_FRACTION:
                counts["insufficient_path"] += 1
                continue
            complete = len(rows) == expected
            counts["baseline_complete_paths"] += int(complete)
            gated = False
            continuation = None
            pre = _prints(times, values, bell.replace(hour=4, minute=0), bell)
            if pre:
                counts["with_premarket"] += 1
                spread = max(r[1] for r in pre.values()) / min(r[2] for r in pre.values()) - 1
                if spread * 100 >= REACH_MIN_PREMARKET_RANGE:
                    counts["premarket_pass"] += 1
                    evidence = archive.reach(symbol, bell)
                    gated = ((evidence["prior_session_range"] or 0) >= REACH_MIN_PRIOR_RANGE
                             and (evidence["premarket_range"] or 0) >= REACH_MIN_PREMARKET_RANGE)
                    if gated:
                        counts["gated_complete_paths"] += int(complete)
                        last = pre.get((bell - INTERVAL).timestamp())
                        if last:
                            high, low = max(r[1] for r in pre.values()), min(r[2] for r in pre.values())
                            position = (last[3] - low) / (high - low)
                            continuation = position <= .25 if side == "short" else position >= .75
            outcome = _outcome(rows, opening[0], config, short=side == "short")
            observations[side].append(_Observation(day.isoformat(), symbol, outcome, complete, gated,
                                                   observed is not None and day > observed, continuation))
    for counts in coverage.values():
        counts.update(common)
    return {side: _report(side, observations[side], coverage[side], partial) for side in SIDES}


def audit(bars: Path, start: date = date.min, end: date = date.max, *, side: str = "long",
          supplemental: Path | None = None, backfill: Path | None = None,
          symbols: Iterable[str] | None = None, first_seen: Mapping[str, str] | None = None) -> dict:
    """Compatibility entry point for a single direction."""
    if side not in SIDES:
        raise ValueError("Invalid audit direction")
    return audit_both(bars, start, end, supplemental=supplemental, backfill=backfill,
                      symbols=symbols, first_seen=first_seen)[side]


def merge_reports(reports: Iterable[dict], *, keep_partial: bool = False,
                  after: str | None = None, through: str | None = None) -> dict:
    """Merge disjoint explicit ticker batches by observation, never by averaging rates."""
    names: set[str] = set()
    observations: dict[str, list[_Observation]] = {side: [] for side in SIDES}
    coverage = {side: Counter(symbols=0) for side in SIDES}
    window = None
    for report in reports:
        sample = report["long"].get("_partial")
        if not sample:
            raise ValueError("Merging requires reports computed with explicit symbols")
        interval = sample["start"], sample["end"]
        group = set(sample["symbols"])
        if group & names or (window is not None and interval != window):
            raise ValueError("Overlapping symbols or mismatched date windows in audit batches")
        window = interval
        names.update(group)
        seen = set()
        for side in SIDES:
            result = report[side]
            batch = result.get("_partial")
            if (not batch or result["version"] != STUDY_VERSION or result["rules"] != REACH_RULES
                    or result["side"] != side or batch["symbols"] != sample["symbols"]
                    or (batch["start"], batch["end"]) != window):
                raise ValueError("Incompatible audit batches")
            coverage[side].update(result["coverage"])
            for item in batch["rows"]:
                row = _Observation(*item)
                key = row.symbol, row.day
                if row.symbol not in group or key in seen or not interval[0] <= row.day <= interval[1]:
                    raise ValueError("Duplicate or out-of-scope audit observation")
                seen.add(key)
                if (after and row.day <= after) or (through and row.day > through):
                    continue
                observations[side].append(row)
    partial = None
    if keep_partial and window is not None:
        partial = {"symbols": sorted(names), "start": window[0], "end": window[1]}
    # File-level counters cannot be partitioned reliably by session.
    if after or through:
        coverage = {side: Counter(symbols=len(names)) for side in SIDES}
    return {side: _report(side, observations[side], coverage[side], partial) for side in SIDES}
