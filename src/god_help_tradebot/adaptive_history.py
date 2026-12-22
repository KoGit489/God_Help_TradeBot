"""Causal M5 reconstructions, bounded auxiliary training and decision diagnostics.

A bar crossing a threshold does not establish that an order filled. The
threshold signs are training proxies, never realized P&L. Ambiguous bars
and incomplete paths cannot supply labels. The original finalist evidence
and execution counts are independent of this module.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from math import isfinite
from time import monotonic

from . import cohort_audit, market_context, signal_features
from .execution_evidence import source_time
from .finalist_models import SIDES, STOP, TARGET
from .historical_inputs import valid_symbol
from .locked_validation import _load, _seal, digest
from .schedule import EASTERN, get_trading_session
from .screen import MarketSnapshot
from .selection_signals import REACH_RULES, SELECTION_RULES, premarket_rejections

RULES = "archived-signal-proxy-v3"
MAX_SESSIONS = 5 * 253
ERRORS = (KeyError, AttributeError, ValueError, TypeError, ArithmeticError, OSError, RecursionError)


def opening(symbol, side, cutoff, pre, readings, benchmark, history):
    """Known tickers with verified movement gate. Freeze before opening price or path."""
    if side not in SIDES or not pre or any(stamp >= cutoff.timestamp() for stamp in pre):
        return None
    rows = [pre[t] for t in sorted(pre)]
    price = rows[-1][3]
    tested = premarket_rejections(rows) if len(rows) == 65 else (None, None)
    relative = readings.get("relative_strength")
    snap = MarketSnapshot(
        symbol, price, readings["gap"], int(readings["premarket_volume"]), 0, price, price,
        min(b[2] for b in rows), max(b[1] for b in rows), live_quote_available=False,
        same_time_relative_volume=readings.get("same_time_volume_ratio"),
        market_relative_strength=100*relative if relative is not None else None,
        benchmark_return_pct=100*benchmark if benchmark is not None and relative is not None else None,
        premarket_high_rejected=tested[0], premarket_low_rejected=tested[1],
        prior_session_range=readings["prior_session_range"], premarket_range=readings["premarket_range"],
        selection_history_days=history, selection_asof=cutoff.isoformat(), selection_rules=SELECTION_RULES,
        reach_asof=cutoff.isoformat(), reach_rules=REACH_RULES)
    return dict(day=cutoff.date().isoformat(), symbol=symbol, tier="main", side=side,
                time=cutoff.isoformat(), score=snap.volume, strategy="range", population="range_only",
                **signal_features.main(snap, side))


def _population(row):
    expected = "range_only" if row["tier"] == "main" and row["strategy"] == "range" else "profile"
    if row.get("population", expected) != expected:
        raise ValueError("invalid historical population")
    return expected


class Rosters:
    """Keep the first directional rosters and fixed-clock comparisons in bounded space."""
    def __init__(self):
        self.rosters = defaultdict(list)
        self.days = defaultdict(set)

    def add(self, scans):
        for row in scans:
            day, tier = row["day"], row["tier"]
            population = _population(row)
            dates = self.days[tier, population]
            if day not in dates and len(dates) == MAX_SESSIONS:
                earliest = min(dates)
                if day < earliest:
                    continue
                dates.remove(earliest)
                for k in [k for k in self.rosters if k[:2] == (earliest, tier) and k[-1] == population]:
                    del self.rosters[k]
            dates.add(day)
            self.rosters[day, tier, row["side"], row["time"], population].append(row)

    def records(self, *, all_names=False):
        def order(r):
            return r["strategy"] == "participation", -r["score"], r.get("fixed_rank") or 0, r["symbol"]
        return [dict(r, rank=i) for key in sorted(self.rosters)
                for i, r in enumerate(sorted(self.rosters[key], key=order), 1) if all_names or i <= 3]


def _rosters(scans, now):
    groups = defaultdict(list)
    seen = set()
    for r in scans:
        day = date.fromisoformat(r["day"])
        stamp = source_time(r["time"])
        tier = r["tier"]
        population = _population(r)
        session = get_trading_session(day)
        if (not session or stamp is None or stamp.astimezone(EASTERN).date() != day or tier not in TARGET
                or r["side"] not in SIDES or not valid_symbol(r["symbol"])
                or type(r["score"]) not in (int, float) or not isfinite(r["score"])
                or r["outcome"] not in ("target", "stop", "neither", "unmeasured", "ambiguous_stop")
                or r["regime"] not in signal_features.REGIMES
                or any(r[k] is not None and (type(r[k]) not in (float, int) or not 0 <= r[k] <= 1)
                       for k in signal_features.FIELDS)):
            raise ValueError("invalid reconstructed observation")
        minutes = (stamp-session.market_open).total_seconds()/60
        if minutes not in ((-5,) if tier == "main" else (15, 30, 60, 90)):
            raise ValueError("unknown reconstruction clock")
        key = r["day"], tier, int(minutes), r["symbol"]
        if key in seen:
            raise ValueError("overlapping archived populations")
        seen.add(key)
        if now >= session.market_close:
            groups[r["day"], tier, r["side"], int(minutes), population].append(r)
    for g in groups.values():
        if (not g or len({r["symbol"] for r in g}) != len(g)
                or [r["rank"] for r in g] != list(range(1, len(g)+1))):
            raise ValueError("invalid archived roster")
    return groups


def replay(root, data, now, *, deadline=float("inf"), study=None):
    """Reuse the existing ticker pass. One label per name on the *first* roster.

    A historical import first seen this week cannot influence a fit whose
    as-of cutoff was last week. Bind the first availability date to a digest
    of the exact features, ranks and outcomes rather than assigning it from
    bar dates. Revisions never overwrite prior snapshots.
    """
    report = dict(status="waiting_for_history", rules=RULES, promotion_eligible=False, rows=[],
                  method="Prior sightings only. Completed M5 brackets are training proxies. "
                         "No credit for fills, profitable closes, execution, borrowing or independent sessions.")
    try:
        if study is None:
            from .main_research import build
            study = build(root / "webull", seconds=max(0., min(20., deadline - monotonic())))
        scans = study.pop("_adaptive_scans", [])
        if study.get("status") != "measured" or study.get("promotion_eligible") is not False or not scans:
            return report
        if monotonic() >= deadline:
            raise TimeoutError
        if now.utcoffset() is None:
            raise ValueError("invalid publication time")
        today = now.astimezone(EASTERN).date()
        groups = _rosters(scans, now)
        report["population_training"] = cohort_audit.benchmark(groups)
        if "opening_archive" in study:
            report["opening_status"] = study["opening_archive"]["status"]
        first, clock_summary = set(), defaultdict(Counter)
        selected = defaultdict(list)
        counts = Counter()
        for (day, tier, side, minute, population), group in sorted(groups.items()):
            if population != "profile":
                # Range-only estimates are diagnostic. They cannot rank a
                # profile, affect fit weights or count as promotion dates.
                continue
            timing = clock_summary[f"{tier}/{side}/{minute}"]
            timing[group[0]["outcome"]] += 1
            timing["sessions"] += 1
            if (day, tier, side) in first:
                continue
            first.add((day, tier, side))
            counts["directional_rosters"] += 1
            counts["offered"] += len(group)
            measured = [r for r in group if r["outcome"] not in ("ambiguous_stop", "unmeasured")]
            if len(measured) != len(group):
                counts["censored_rosters"] += 1
                counts["censored_names"] += len(group) - len(measured)
            if measured:
                counts["additional_measured"] += sum(r["rank"] > 3 for r in measured)
                counts[f"{tier}/{side}"] += len(measured)
                selected[day, tier].extend(measured)
        output = []
        for (day, tier), slate in sorted(selected.items()):
            if monotonic() >= deadline:
                raise TimeoutError
            # Re-receiving identical bars from an additional source must
            # not move the first availability of unchanged fit inputs.
            provenance = {"bar_source", "open_source", "quality", "fixed_rank"}
            signature = digest([RULES, [{k: v for k, v in row.items() if k not in provenance}
                                        for row in slate]])
            path = root / "adaptive-history" / (signature[:32]+".json")
            receipt = _seal(path, dict(signature=signature, available_day=today.isoformat()))
            available = date.fromisoformat(receipt["available_day"])
            if receipt["signature"] != signature or not date.fromisoformat(day) <= available <= today:
                raise ValueError("invalid archive receipt")
            for r in slate:
                proxy = {"target": TARGET[tier], "stop": -STOP[tier], "neither": 0.}[r["outcome"]]
                output.append(dict(r, net_return=proxy, available_day=available.isoformat(),
                                   source="historical_bars", promotion_eligible=False))
        report.update(status="measured" if output else "waiting_for_labels", rows=output, samples=len(output),
                      coverage=dict(counts), first_by_clock={k: dict(v) for k, v in sorted(clock_summary.items())})
    except TimeoutError:
        report.update(status="processing")
    except ERRORS as error:
        report.update(status="invalid", error=type(error).__name__)
    return report


def _distance(row, other):
    # A fixed distance and a minimum overlap keep sparse examples from
    # appearing artificially close. No ticker or outcome enters the distance.
    keys = [k for k in signal_features.FIELDS if row.get(k) is not None and other.get(k) is not None]
    return sum(abs(row[k]-other[k]) for k in keys)/len(keys) if len(keys) >= 5 else None


def diagnostics(rows, *, trades=(), archive=()):
    """Descriptive comparisons only. Do not infer a fill or causality from a sampled path."""
    groups, decisions = defaultdict(list), {}
    for row in rows:
        if row["outcome"] in ("target", "stop", "neither") and row.get("source") != "historical_bars":
            groups[row["tier"], row["side"], row["day"]].append(row)
    for trade in trades.values() if isinstance(trades, dict) else trades:
        opened = source_time(trade.get("opened_at"))
        if opened:
            side = trade.get("side", trade.get("direction"))
            tier = trade.get("tier", "fallback" if trade.get("fallback") else "main")
            decisions[tier, side, opened.astimezone(EASTERN).date().isoformat()] = trade
    reports = {}
    earlier = defaultdict(list)
    for r in archive:
        if r.get("promotion_eligible") is False and r.get("source") == "historical_bars":
            earlier[r["tier"], r["side"]].append(r)
    for tier in TARGET:
        for side in SIDES:
            clocks, counts, causes = defaultdict(Counter), Counter(), Counter()
            history, latest = [], None
            for key in sorted(k for k in groups if k[:2] == (tier, side)):
                slate = sorted(groups[key], key=lambda r: r.get("rank") or 99)
                first = slate[0]
                complete = len(slate) == 3 and [r.get("rank") for r in slate] == [1, 2, 3]
                counts["sessions"] += 1
                if complete:
                    counts["complete"] += 1
                    counts["leader_target"] += int(first["outcome"] == "target")
                    counts["other_target_on_miss"] += int(first["outcome"] != "target"
                                                          and any(r["outcome"] == "target" for r in slate[1:]))
                stamp = source_time(first.get("time"))
                if stamp:
                    clock = stamp.astimezone(EASTERN).strftime("%H:%M")
                    window = "opening" if tier == "main" else (
                        "early" if clock < "10:30" else "relaxed" if clock < "11:00" else "mandatory")
                    clocks[window][first["outcome"]] += 1
                trade = decisions.get(key)
                chosen = next((r for r in slate if trade and r["symbol"] == trade["symbol"]
                               and source_time(r.get("time")) and source_time(r["time"]) <=
                               source_time(trade["opened_at"])), None)
                if trade:
                    pnl = trade.get("realized_pct")
                    if trade.get("partial") or not chosen or pnl is None:
                        causes["unmatched_or_partial"] += 1
                    elif pnl <= 0:
                        if chosen["outcome"] == "target":
                            causes["paper_and_sample_disagree"] += 1
                        elif complete and any(r["outcome"] == "target" for r in slate):
                            causes["alternative_hit"] += 1
                        elif complete and all(r["outcome"] == "stop" for r in slate):
                            causes["all_stopped"] += 1
                        else:
                            causes["unresolved_loss"] += 1
                probe = chosen or first
                # One closest different name per previous date. No future
                # examples or selection by realized outcome.
                matches = []
                for panel in history[-MAX_SESSIONS:]:
                    peers = [(d, r["symbol"], r["outcome"]) for r in panel
                             if r["symbol"] != probe["symbol"] and (d := _distance(probe, r)) is not None]
                    if peers:
                        matches.append(min(peers))
                neighbors = sorted(matches, key=lambda v: v[0])[:10]
                latest = dict(day=key[2], symbol=probe["symbol"], similar_dates=len(neighbors),
                              outcomes=dict(Counter(v[2] for v in neighbors)))
                history.append(slate)
            if latest:
                # Retrospective context only. An old session imported today
                # must never masquerade as information known at the decision.
                analogs = {}
                for r in earlier[tier, side]:
                    if (r["day"] >= latest["day"] or r["symbol"] == probe["symbol"]
                            or r["regime"] != probe["regime"] or r["regime"] == "unknown"):
                        continue
                    d = _distance(probe, r)
                    if d is not None:
                        item = (d, r["symbol"], r["day"], r["outcome"], r["available_day"])
                        analogs[r["day"]] = min(item, analogs.get(r["day"], item))
                peers = sorted(analogs.values())[:10]
                latest["historical_analogs"] = dict(
                    dates=len(peers), years=sorted({r[2][:4] for r in peers}),
                    outcomes=dict(Counter(r[3] for r in peers)),
                    known_before_decision=sum(r[4] < latest["day"] for r in peers))
            reports[f"{tier}/{side}"] = dict(selection=dict(counts), timing={k: dict(v) for k,v in clocks.items()},
                                              attribution=dict(causes), latest=latest)
    return dict(promotion_eligible=False, groups=reports)
