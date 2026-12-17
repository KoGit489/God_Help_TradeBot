"""Offline diagnostic of the opening range filter, independent of selection and fills.

Run from the checkout with python -B scripts/audit_reach.py [research/webull/bars].
Each observation is one symbol-day. OHLC touches are not executable prices.
"""
from __future__ import annotations

import argparse
import json
import sys
from array import array
from bisect import bisect_left
from collections import Counter
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from functools import cache
from math import isfinite
from pathlib import Path

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.schedule import EASTERN, get_trading_session
from god_help_tradebot.screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
from god_help_tradebot.selection_signals import INTERVAL, REACH_MIN_SESSION_FRACTION, REACH_RULES, SelectionArchive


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


def _summary(counts: Counter, days: set[date]) -> dict:
    n = counts.total()
    return dict(symbol_days=n, days=len(days), targets=counts["target"],
                stops=counts["stop"] + counts["ambiguous_stop"], ambiguous_stops=counts["ambiguous_stop"],
                neither=counts["neither"], target_rate=counts["target"] / n if n else None)


def audit(bars: Path, start: date = date.min, end: date = date.max, *, side: str = "long",
          supplemental: Path | None = None) -> dict:
    """Visit each archive once. Only expensive premarket outliers need multi-day reach calculations."""
    if side not in ("long", "short") or start > end:
        raise ValueError("Invalid audit direction or dates")
    short = side == "short"
    archive = SelectionArchive(bars, supplemental=supplemental) if supplemental else SelectionArchive(bars)
    cohorts: dict[str, list[tuple[date, str, str, bool]]] = {"baseline": [], "gated": []}
    config = regular_session_strategy(BotConfig())
    baseline, gated, coverage = Counter(), Counter(), Counter()
    baseline_days, gated_days = set(), set()
    symbols = {d.name[:-3] for root in (bars, supplemental) if root is not None
               for d in root.glob("*-M5") if d.is_dir()}
    for symbol in sorted(symbols):
        times, values = archive._load(symbol)
        coverage["symbols"] += 1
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
            coverage["in_band_opens"] += 1
            close = _prints(times, values, prior, prior + INTERVAL).get(prior.timestamp())
            if not close:
                coverage["missing_prior_close"] += 1
                continue
            if opening[0] == close[3] or (opening[0] < close[3]) != short:
                continue
            rows = _prints(times, values, bell, cutoff)
            expected = (cutoff - bell) / INTERVAL
            if len(rows) < expected * REACH_MIN_SESSION_FRACTION:
                coverage["insufficient_path"] += 1
                continue
            outcome = _outcome(rows, opening[0], config, short=short)
            observation = (day, symbol, outcome, len(rows) == expected)
            cohorts["baseline"].append(observation)
            baseline[outcome] += 1
            baseline_days.add(day)
            coverage["baseline_complete_paths"] += int(len(rows) == expected)
            pre = _prints(times, values, bell.replace(hour=4, minute=0), bell)
            if not pre:
                continue
            coverage["with_premarket"] += 1
            spread = max(r[1] for r in pre.values()) / min(r[2] for r in pre.values()) - 1
            if spread * 100 < REACH_MIN_PREMARKET_RANGE:
                continue
            coverage["premarket_pass"] += 1
            evidence = archive.reach(symbol, bell)
            if ((evidence["prior_session_range"] or 0) >= REACH_MIN_PRIOR_RANGE
                    and (evidence["premarket_range"] or 0) >= REACH_MIN_PREMARKET_RANGE):
                cohorts["gated"].append(observation)
                gated[outcome] += 1
                gated_days.add(day)
                coverage["gated_complete_paths"] += int(len(rows) == expected)
    if not coverage["symbols"]:
        raise ValueError(f"No *-M5 symbol directories found in {bars}")
    def describe(values):
        return {**_summary(Counter(r[2] for r in values), {r[0] for r in values}),
                "distinct_symbols": len({r[1] for r in values})}

    # Fixed calendar boundaries, independent of the outcomes. These are descriptive
    # stability checks only, never validation data for tuning the production strategy.
    def quarter(day):
        return f"{day.year}-Q{1 + (day.month - 1) // 3}"

    periods = sorted({quarter(day) for day in baseline_days})
    comparison = "below" if short else "above"
    return {
        "rules": REACH_RULES, "side": side,
        "sample": f"In-band open {comparison} preceding session's final M5 close, 09:30 ET. "
                  "No signal ranking, borrow or fills. Gap direction does not identify intraday reversals.",
        "price_multiple": {"target": 0.70 if short else 1.30, "stop": 1.10 if short else 0.90},
        "complete_paths": {k: describe([r for r in v if r[3]]) for k, v in cohorts.items()},
        "quarters": {q: {k: describe([r for r in v if quarter(r[0]) == q])
                         for k, v in cohorts.items()} for q in periods},
        "method": "Count both touches as a stop. Omit the M5 bar spanning the closing-minute exit. "
                  "Require at least 60/77 of session prints. Gaps may hide earlier touches.",
        "first_day": min(baseline_days).isoformat() if baseline_days else None,
        "last_day": max(baseline_days).isoformat() if baseline_days else None,
        "coverage": dict(coverage),
        "baseline": _summary(baseline, baseline_days),
        "gated": _summary(gated, gated_days),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bars", nargs="?", type=Path, default=Path("research/webull/bars"))
    parser.add_argument("--start", type=date.fromisoformat, default=date.min)
    parser.add_argument("--end", type=date.fromisoformat, default=date.max)
    parser.add_argument("--side", choices=("long", "short", "both"), default="both")
    parser.add_argument("--supplemental", type=Path, help="Also include the Webull forward-bars directory")
    args = parser.parse_args()
    if args.end < args.start:
        parser.error("--end must be on or after --start")
    try:
        sides = ("long", "short") if args.side == "both" else (args.side,)
        reports = {s: audit(args.bars, args.start, args.end, side=s, supplemental=args.supplemental) for s in sides}
        print(json.dumps(reports, indent=2, sort_keys=True))
    except ValueError as error:
        parser.error(str(error))
