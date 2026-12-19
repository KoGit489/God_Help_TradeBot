"""Observed executable-side marks, isolated from signal selection and order handling."""
from __future__ import annotations

from decimal import Decimal
import json
from math import isfinite
from pathlib import Path
from statistics import median

from .execution_evidence import executable, source_time
from .historical_inputs import valid_symbol
from .schedule import EASTERN


class Excursions:
    """Gross bid/ask excursions from the then-known entry basis. A mark is not a fill."""

    def __init__(self, start, short):
        self.start = self.previous = start
        self.short = short
        self.count = self.gap = 0
        self.last = self.best = self.worst = None
        self.best_seconds = self.worst_seconds = None
        self.covered_size = 0

    def mark(self, now, book, basis, size=1, *, after=None):
        if (basis <= 0 or not executable(book, now) or now < self.previous
                or book.asof <= (after or self.start) or self.last and book.asof <= self.last):
            return
        percent = ((1 - book.ask / basis) if self.short else (book.bid / basis - 1)) * 100
        elapsed = (now - self.start).total_seconds()
        self.count += 1
        self.covered_size += int((book.ask_volume if self.short else book.bid_volume) >= size)
        self.gap = max(self.gap, (now-self.previous).total_seconds())
        self.last, self.previous = book.asof, now
        if self.best is None or percent > self.best:
            self.best, self.best_seconds = percent, elapsed
        if self.worst is None or percent < self.worst:
            self.worst, self.worst_seconds = percent, elapsed

    def result(self, end):
        gap = max(self.gap, (end-self.previous).total_seconds())
        return dict(samples=self.count, full_size_marks=self.covered_size, max_gap_seconds=gap,
                    mfe_pct=float(max(0, self.best)) if self.count else None,
                    mae_pct=float(min(0, self.worst)) if self.count else None,
                    best_pct=float(self.best) if self.count else None,
                    worst_pct=float(self.worst) if self.count else None,
                    seconds_to_best=self.best_seconds, seconds_to_worst=self.worst_seconds)


def overview(samples):
    rows = [r for r in samples if r and r.get("samples")]
    def middle(field):
        return median(r[field] for r in rows) if rows else None
    return dict(paths=len(rows), median_mfe_pct=middle("mfe_pct"), median_mae_pct=middle("mae_pct"),
                median_seconds_to_best=middle("seconds_to_best"), median_seconds_to_worst=middle("seconds_to_worst"),
                marks=sum(r["samples"] for r in rows), full_size_marks=sum(r["full_size_marks"] for r in rows))


class CampaignPaths:
    """Use each fill only after receipt. End the path at the first exit, before any residual liquidation."""

    def __init__(self):
        self.current = {}
        self.completed = []

    def fill(self, trade, now, *, entering):
        key = trade["trade_id"]
        if key not in self.current:
            self.current[key] = dict(path=Excursions(source_time(trade["opened_at"]), trade["direction"] == "short"),
                                     end=None, partial=not entering or source_time(trade["opened_at"]) != now)
        current = self.current[key]
        if entering:
            current.update(after=now, basis=Decimal(trade["entry_notional"]) / trade["entry_quantity"],
                           shares=trade["entry_quantity"], symbol=trade["symbol"])
        elif not current["end"]:
            current["end"] = now

    def observe(self, now, book):
        for current in self.current.values():
            if current.get("symbol") == book.symbol and not current["end"]:
                current["path"].mark(now, book, current["basis"], current["shares"], after=current["after"])

    def finish(self, trade, data=None):
        current = self.current.pop(trade["trade_id"], None)
        path = current["path"].result(current["end"]) if current and current["end"] else {}
        row = dict(symbol=trade["symbol"], side=trade["direction"], tier="fallback" if trade.get("fallback") else "main",
                   opened_at=trade["opened_at"], closed_at=trade["closed_at"],
                   trigger=trade.get("exit_trigger"), realized_pct=float(100 * (
                       Decimal(trade["exit_notional"]) / Decimal(trade["entry_notional"]) - 1)
                       * (-1 if trade["direction"] == "short" else 1)),
                   excursions=path, partial=not current or current["partial"] or not path.get("samples")
                   or path["max_gap_seconds"] > 30, promotion_eligible=False)
        self.completed.append(row)
        if data is not None:
            directory = Path(data) / "paper_paths"
            day = source_time(trade["opened_at"]).astimezone(EASTERN).date()
            path = directory / f"{day}.jsonl"
            if path.is_symlink() or directory.is_symlink() or directory.parent.is_symlink():
                raise ValueError("unsafe campaign journal")
            directory.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf8") as out:
                out.write(json.dumps(row, allow_nan=False) + "\n")
            self.completed.clear()


def campaign_report(rows):
    groups = {}
    for tier in ("main", "fallback"):
        for side in ("long", "short"):
            cohort = [r for r in rows if r["tier"] == tier and r["side"] == side]
            valid = [r for r in cohort if not r["partial"]]
            groups[f"{tier}_{side}"] = dict(observed=len(cohort), incomplete=len(cohort)-len(valid),
                                            **overview([r["excursions"] for r in valid]))
    return dict(promotion_eligible=False, by_tier=groups,
                method="Gross bid for longs and ask for shorts from contemporaneous average priced fills through "
                       "the first exit. Marks are sampled, not guaranteed full-size fills. Restarts and gaps over "
                       "30 seconds exclude a path from medians.")


def paper_history(data, now):
    """One campaign per session. Exclude partial paths from medians and flag conflicting summaries."""
    days, invalid = {}, set()
    directory = data / "paper_paths"
    for path in sorted(directory.glob("????-??-??.jsonl")):
        try:
            if path.is_symlink() or directory.is_symlink() or path.stat().st_size > 65536:
                raise ValueError
            for raw in path.read_text(encoding="utf8").splitlines():
                row = json.loads(raw)
                opened, closed = source_time(row["opened_at"]), source_time(row["closed_at"])
                if (not opened or not closed or closed < opened or opened.astimezone(EASTERN).date().isoformat() != path.stem
                        or row["side"] not in ("long", "short") or row["tier"] not in ("main", "fallback")
                        or type(row["partial"]) is not bool or not valid_symbol(row["symbol"])
                        or not isfinite(row["realized_pct"]) or row["promotion_eligible"] is not False):
                    raise ValueError
                if not row["partial"] and (not row["excursions"]["samples"] or
                        any(not isfinite(v) for v in row["excursions"].values())):
                    raise ValueError
                if closed > now:
                    continue
                campaign_report([row])
                if days.setdefault(path.stem, row) != row:
                    raise ValueError
        except (OSError, ValueError, TypeError, AttributeError, KeyError, ArithmeticError):
            days.pop(path.stem, None)
            invalid.add(path.stem)
    return dict(campaign_report(list(days.values())), invalid=sorted(invalid), sessions=len(days)), days
