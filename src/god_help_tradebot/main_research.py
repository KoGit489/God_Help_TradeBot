"""Resumable, research-only initial-move study on Webull M5 archives.

One winner per side and model per day is frozen before examining path quality.
The archive is selected retrospectively. Even held-out results cannot promote.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter, defaultdict, deque
from datetime import date, datetime, timedelta
from hashlib import sha256
from itertools import combinations
from math import sqrt
from pathlib import Path
from statistics import median
from time import monotonic
from typing import NamedTuple

from .config import BotConfig, regular_session_strategy
from .historical_inputs import valid_symbol
from .historical_study import _intact, _stamp, collection
from .history_backfill import roster_hash
from . import adaptive_history, main_diagnostics, opening_archive, opening_comparison, opening_discovery, fallback_history
from .main_features import (FAMILIES, FIELDS, SETUPS, SPECIALISTS, WINDOWS, alternate_setups, bearish_evidence,
                            bearish_strength, context, features, finalist_inputs, interval_volumes, matched_volume,
                            movement_potential, nominees)
from .reach_study import _bounds, _outcome, _prints
from .research import read_json, write_json
from .schedule import EASTERN, replay_calendar
from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
from .selection_signals import (
    BENCHMARKS, INTERVAL, LOOKBACK, MAX_HISTORY, MIN_HISTORY, REACH_MIN_SESSION_FRACTION, SelectionArchive,
)

RULES = "causal-opening-families-v5"
MIN_TRAIN_DAYS = 20
MIN_TRAIN_SYMBOLS = 5


class Observation(NamedTuple):
    day: str
    symbol: str
    after_sighting: bool
    model: str | None
    score: float
    volume: float
    gate: str | None
    regime: str
    long: str
    short: str
    move: str | None = None
    setups: tuple[tuple[str, float], ...] = ()
    potential: float | None = None
    potential_basis: str = "unavailable"
    alternatives: tuple[tuple[str, float], ...] = ()
    bearish: dict[str, bool] | None = None
    short_strength: float | None = None
    inputs: dict[str, dict[str, float | None]] | None = None
    decision_at: str | None = None
    last_mark: float | None = None


def _moments(stats, values):
    # Pairwise-complete, within-family linear redundancy audit at the shortest horizon.
    for group in FAMILIES.values():
        for a, b in combinations(group, 2):
            x, y = values.get(a + "_15m"), values.get(b + "_15m")
            if x is None or y is None:
                continue
            row = stats.setdefault(a + "/" + b, [0.] * 6)
            for i, v in enumerate((1, x, y, x*x, y*y, x*y)):
                row[i] += v


def _redundant(stats):
    rows = []
    for pair, (n, sx, sy, xx, yy, xy) in sorted(stats.items()):
        if n < 30 or n*xx <= sx*sx or n*yy <= sy*sy:
            continue
        correlation = (n*xy - sx*sy) / sqrt((n*xx - sx*sx)*(n*yy - sy*sy))
        if abs(correlation) >= .90:
            rows.append(dict(pair=pair, measured=int(n), correlation=round(correlation, 4)))
    return rows


def _market(archive, bell, start=None):
    start = start or bell.replace(hour=4, minute=0)
    returns = []
    for symbol in BENCHMARKS:
        prints = _prints(*archive._load(symbol), start, bell)
        if len(prints) != (bell - start) / INTERVAL:
            return None
        returns.append(prints[(bell-INTERVAL).timestamp()][3] / prints[start.timestamp()][0] - 1)
    return sum(returns) / len(returns)


def _reason(last, readings, gate, side):
    """First reason a complete-path target would miss the pre-open range proxy."""
    if not last:
        return "missing_0920"
    if not readings:
        return "preopen_out_of_band"
    if "gap" not in readings:
        return "missing_prior_close"
    if "prior_session_range" not in readings:
        return "unknown_prior_range"
    if readings["prior_session_range"] < REACH_MIN_PRIOR_RANGE:
        return "prior_range"
    if readings["premarket_range"] < REACH_MIN_PREMARKET_RANGE:
        return "premarket_range"
    return "passed_range_and_direction" if gate == side else "gap_direction"


def _stock(archive, symbol, first_seen, config, markets, *, earlier=None):
    """Roll completed prior sessions forward once per ticker. No future-bar feature lookups."""
    times, values = archive._load(symbol)
    coverage, available, missing = Counter(), Counter(), Counter()
    stats, observations, early_exclusions = {}, [], []
    contrasts, matched = Counter(), Counter()
    prior = deque(maxlen=MAX_HISTORY)
    volumes = deque(maxlen=MAX_HISTORY)
    fallback = fallback_history.StockHistory()
    clocks = opening_archive.Stock(archive.root, symbol)
    adaptive = []
    i = 0
    while i < len(times):
        local = datetime.fromtimestamp(times[i], EASTERN)
        day = local.date()
        tomorrow = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        i = bisect_left(times, tomorrow.timestamp(), lo=i+1)
        if not (bounds := _bounds(day)):
            continue
        bell, end, previous = bounds
        # The 09:25 candle closes at 09:30. Its final price is not available before the bell.
        cutoff = bell - INTERVAL
        full_pre = _prints(times, values, bell.replace(hour=4, minute=0), bell)
        pre = {t: b for t, b in full_pre.items() if t < cutoff.timestamp()}
        last = pre.get((cutoff - INTERVAL).timestamp())
        known = bool(first_seen and day.isoformat() > first_seen)
        close = _prints(times, values, previous, previous + INTERVAL).get(previous.timestamp())
        ranges = [v for t, v in prior if v is not None and t >= bell - LOOKBACK]
        readings = {}
        decision = gate = None
        entries = []
        bearish = short_strength = inputs = None
        intervals = interval_volumes(pre, cutoff)
        regime = "unknown"
        if last and config.accepts_price(last[3]):
            if cutoff not in markets:
                markets[cutoff] = _market(archive, cutoff)
            prior_volume = [(v, windows) for t, v, windows in volumes if t >= bell - LOOKBACK]
            readings = features(pre, cutoff, close[3] if close else None,
                                median(ranges) if len(ranges) >= MIN_HISTORY else None,
                                [v for v, _ in prior_volume if v is not None], markets[cutoff])
            readings.update(context(pre, cutoff))
            matched["eligible"] += 1
            matched["full_premarket"] += int("same_time_volume_ratio" in readings)
            paired = matched_volume(intervals, [windows for _, windows in prior_volume], MIN_HISTORY)
            if paired:
                minutes, days, ratio = paired
                readings["matched_interval_volume_ratio"] = ratio
                matched["interval"] += 1
                matched[f"window_{minutes}m"] += 1
                matched[f"prior_days_{days}"] += 1
                matched["additional"] += int("same_time_volume_ratio" not in readings)
            else:
                matched["missing_interval"] += 1
            coverage["preopen_in_band"] += 1
            available.update(readings.keys())
            _moments(stats, readings)
            gap = readings.get("gap")
            if gap is not None:
                if ((readings.get("prior_session_range") or 0) >= REACH_MIN_PRIOR_RANGE
                        and readings["premarket_range"] >= REACH_MIN_PREMARKET_RANGE and gap):
                    gate = "long" if gap > 0 else "short"
                regime = "up_gap" if gap > 4 else "down_gap" if gap < -4 else "quiet"
            for side, models in SPECIALISTS.items():
                for candidate in nominees(readings, side, config):
                    entries.append((candidate.model, candidate.score))
                    if candidate.model in models:
                        decision = candidate
            potential, basis = movement_potential(readings, config)
            alternatives = tuple(alternate_setups(readings, config))
            if known and "return_15m" in readings:
                key = ("opening_15m", cutoff)
                if key not in markets:
                    markets[key] = _market(archive, cutoff, cutoff - timedelta(minutes=15))
                bearish = bearish_evidence(pre, cutoff, close[3] if close else None, markets[key])
                if potential is not None:
                    if any(bearish.values()):
                        short_strength = bearish_strength(readings)
                    if entries or alternatives or short_strength is not None:
                        inputs = finalist_inputs(pre, cutoff, readings, config)

        projected = None
        dated = bool(known or earlier and day.isoformat() > earlier)
        # The old range proxy retains its original dated roster. New names
        # must pass the fixed 09:25 profile reconstruction separately.
        if known and gate:
            projected = adaptive_history.opening(
                symbol, gate, cutoff, pre, readings, markets[cutoff],
                len([v for v, _ in prior_volume if v is not None]))
        # Current-day OHLC cannot influence eligibility, ranking or feature availability above.
        path = _prints(times, values, bell, end)
        final = _prints(times, values, end, end + INTERVAL).get(end.timestamp())

        def market(when):
            if when not in markets:
                markets[when] = _market(archive, when)
            return markets[when]

        average, prefix = clocks.add(bell, end, full_pre, close, path, final, dated, config, market)
        fallback.add(archive, symbol, path, bell, end, known, close,
                     median(ranges) if len(ranges) >= MIN_HISTORY else None, markets, config)
        opening = path.get(bell.timestamp())
        expected = (end - bell) / INTERVAL
        if pre or path or final:
            total = sum(r[4] for r in pre.values()) if len(pre) == 65 else None
            volumes.append((bell, total, intervals))
            spread = None
            if opening and len(path) >= expected * REACH_MIN_SESSION_FRACTION:
                spread = (max(r[1] for r in path.values()) - min(r[2] for r in path.values())) / opening[0] * 100
            prior.append((bell, spread))

        outcomes = {"long": "unmeasured", "short": "unmeasured"}
        move = last_mark = None
        if opening and config.accepts_price(opening[0]):
            coverage["in_band_opens"] += 1
            if len(path) == expected:
                coverage["complete_paths"] += 1
                move, up, down = main_diagnostics.first_move(path, opening[0], config)
                last_mark = path[(end - INTERVAL).timestamp()][3] / opening[0] - 1
                for side in outcomes:
                    outcomes[side] = _outcome(path, opening[0], config, short=side == "short")
                    reason = _reason(last, readings, gate, side)
                    main_diagnostics.observe(contrasts, side, outcomes[side], up if side == "long" else down,
                                             reason, readings, known)
                    if outcomes[side] == "target":
                        missing[side + "/" + reason] += 1
                        if not known or not readings:
                            excluded = (reason if known else "unknown_sighting" if not first_seen else
                                        "same_day_sighting" if day.isoformat() == first_seen else "future_sighting")
                            early_exclusions.append((day.isoformat(), side, excluded))
        if projected is not None and prefix:
            # The legacy study below still requires a complete path. Only the
            # auxiliary training stream may use a resolved event before a gap.
            event = prefix[opening_archive.SIDES.index(gate)]
            if average and readings["premarket_volume"] > 0:
                ratio = readings["premarket_volume"] / average
                projected["relative_volume"] = ratio / (1 + ratio)
            adaptive.append(dict(projected, outcome=event.result, evidence=event.evidence))
        if readings:
            observations.append(Observation(day.isoformat(), symbol, known,
                                            decision.model if decision else None, decision.score if decision else 0.,
                                             readings["premarket_volume"], gate, regime, outcomes["long"], outcomes["short"],
                                             move, tuple(entries), potential, basis, alternatives, bearish,
                                             short_strength, inputs, cutoff.isoformat(), last_mark))
    return dict(coverage=coverage, available=available, attribution=missing, moments=stats, rows=observations,
                contrasts=contrasts, matched=matched, early_exclusions=early_exclusions,
                fallback_days=fallback.days, fallback_records=fallback.records,
                adaptive_scans=adaptive + fallback.adaptive, opening_frames=clocks.frames)


def _results(rows, side):
    counts = Counter(getattr(r, side) for r in rows)
    measured = len(rows) - counts["unmeasured"]
    return dict(selected=len(rows), complete=measured, unmeasured=counts["unmeasured"], symbols=len({r.symbol for r in rows}),
                targets=counts["target"], stops=counts["stop"] + counts["ambiguous_stop"],
                ambiguous_stops=counts["ambiguous_stop"], neither=counts["neither"],
                target_rate=counts["target"] / measured if measured else None)


def _best(observations, side, model):
    """Frozen tie-breaks, with no access to outcomes. Missing paths never promote a runner-up."""
    best = {}
    for row in observations:
        value = 0.
        if model == "range":
            if row.gate != side:
                continue
        elif model in SPECIALISTS[side] or model in ("combined", "combined_with_range"):
            if row.model not in SPECIALISTS[side] or model not in ("combined", "combined_with_range", row.model):
                continue
            if model == "combined_with_range" and row.gate is None:
                continue
            value = row.score
        else:
            # Multiple specialists can nominate one name. Never count the same session twice.
            values = [score for name, score in row.setups if name in SETUPS[side]
                      and (model == "competition" or name == model)]
            if not values:
                continue
            value = max(values)
        score = (value, row.volume, row.symbol)
        if row.day not in best or score > best[row.day][0]:
            best[row.day] = (score, row)
    return {d: pair[1] for d, pair in best.items()}


def _validate(picks, baseline, side, folds, *, known_picks=None):
    """Expanding early-day folds, then one locked final block; estimates frozen throughout each block."""
    periods, forecasts, withheld = [], [], 0
    held = []
    for label, start, stop in folds:
        train = [r for d, r in picks.items() if d < start and getattr(r, side) != "unmeasured"]
        test = [r for d, r in picks.items() if start <= d <= stop]
        held.extend(test)
        fit = _results(train, side)
        estimate = None
        if len(train) >= MIN_TRAIN_DAYS and fit["symbols"] >= MIN_TRAIN_SYMBOLS:
            # Conservative Beta smoothing, one observation per day. No threshold/parameter search.
            estimate = (fit["targets"] + 1) / (len(train) + 2)
        for row in test:
            outcome = getattr(row, side)
            if outcome != "unmeasured":
                if estimate is None:
                    withheld += 1
                else:
                    forecasts.append((estimate, int(outcome == "target")))
        paired = [r for r in test if r.day in baseline and getattr(r, side) != "unmeasured"
                  and getattr(baseline[r.day], side) != "unmeasured"]
        periods.append(dict(period=label, start=start, end=stop, training_days=len(train), training_symbols=fit["symbols"],
                            predicted_rate=estimate, evaluation=_results(test, side),
                            paired=_results(paired, side), paired_range=_results([baseline[r.day] for r in paired], side)))
        periods[-1]["stages"] = main_diagnostics.forecasts(train, test, side, MIN_TRAIN_DAYS, MIN_TRAIN_SYMBOLS)
    n = len(forecasts)
    if known_picks is None:
        known_picks = picks
    known = [row for d, row in known_picks.items() if any(start <= d <= stop for _, start, stop in folds)]
    all_rows = list(picks.values())
    return dict(all_days=_results(all_rows, side), out_of_sample=_results(held, side), folds=periods,
                 out_of_sample_after_sighting=_results(known, side),
                 stages=main_diagnostics.calibration(periods),
                 stage_counts=main_diagnostics.stage_counts(all_rows, side),
                regimes={k: _results([r for r in held if r.regime == k], side) for k in sorted({r.regime for r in held})},
                calibration=dict(predictions=n, withheld=withheld,
                                 predicted=sum(p for p, _ in forecasts)/n if n else None,
                                 observed=sum(y for _, y in forecasts)/n if n else None,
                                 brier=sum((p-y)**2 for p, y in forecasts)/n if n else None))


def _study(rows, *, known_only=False):
    # First-seen dates carry no reliable intraday timestamp. Admit a name on the following
    # session at the earliest. Unknown or future names cannot displace a historical winner.
    known = [row for row in rows if row.after_sighting]
    if known_only:
        rows = known
    dates = sorted({r.day for r in rows})
    # All symbols and both directions on a date stay together. Holdout = final fifth of dates.
    folds = []
    offsets = [len(dates)*i//5 for i in range(1, 6)]
    for index, (left, right) in enumerate(zip(offsets, offsets[1:]), 1):
        if left >= MIN_TRAIN_DAYS and right > left:
            folds.append(("holdout" if index == 4 else f"fold_{index}", dates[left], dates[right-1]))
    results = {}
    for side, specialists in SETUPS.items():
        baseline = _best(rows, side, "range")
        models = {"range": baseline}
        for model in (*specialists, "combined", "combined_with_range", "competition"):
            models[model] = _best(rows, side, model)
        results[side] = {model: _validate(picks, baseline, side, folds,
                                          known_picks=picks if known_only else _best(known, side, model))
                         for model, picks in models.items()}
    return results


def build(webull: Path, *, seconds: float = 30) -> dict:
    """Keep an unreadable research archive from interrupting independent execution studies."""
    try:
        return _build(webull, seconds)
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, AttributeError, EOFError) as error:
        return dict(status="invalid_archive", rules=RULES, promotion_eligible=False, error=type(error).__name__)


@replay_calendar()
def _build(webull: Path, seconds: float) -> dict:
    """Reuse ticker summaries only for identical inputs. Never publish partial rates."""
    deadline = monotonic() + seconds
    report = dict(status="processing", promotion_eligible=False, rules=RULES, covered=0, recomputed=0)
    if seconds <= 0:
        return report
    _bounds.cache_clear()
    legacy, forward, extra, tracking = roots = tuple(
        webull / s for s in ("bars", "forward-bars", "backfill-bars", "tracking/backfill-bars"))
    info = collection(webull)
    if any(m["status"] not in (None, "finished", "finished_with_gaps") for m in (info, info["followup"])):
        return {**report, "reason": "collecting"}
    roster = read_json(webull / "backfill-roster.json", [])
    seen = {item["symbol"]: date.fromisoformat(item["first_seen"]).isoformat() for item in roster}
    if (len(seen) != len(roster) or info["symbols"] is not None and len(seen) != info["symbols"]
            or info["roster_hash"] and roster_hash(roster) != info["roster_hash"]
            or info["remaining"] or not _intact(extra, info, seen) or not _intact(tracking, info["followup"], seen)):
        return {**report, "reason": "inconsistent_archive"}

    def names():
        return sorted({p.name[:-3] for root in roots for p in root.glob("*-M5")
                       if p.is_dir() and not p.is_symlink() and valid_symbol(p.name[:-3])})

    symbols = names()
    earlier = opening_archive.sightings(webull)
    def signature_for(name):
        return (_stamp(roots, name, seen.get(name)) +
                adaptive_history.digest([earlier.get(name), opening_archive.minute_stamp(legacy, name)]))

    report["total"] = len(symbols)
    archive = SelectionArchive(legacy, supplemental=forward, backfill=extra, tracking=tracking)
    config = regular_session_strategy(BotConfig())
    override = Path("exchange_calendar.json")
    calendar = sha256(override.read_bytes() if override.exists() else b"").hexdigest()
    benchmark_stamps = [_stamp(roots, s, None) for s in BENCHMARKS]
    rules = (f"{RULES}|{adaptive_history.RULES}|{config.min_symbol_price}|{config.max_symbol_price}|{config.min_average_volume}|"
             f"{REACH_MIN_PREMARKET_RANGE}|{REACH_MIN_PRIOR_RANGE}|{config.target_pct}|{config.stop_pct}|"
             f"{fallback_history.RULES}|{fallback_history.FEATURE_RULES}|{calendar}|{benchmark_stamps}|{opening_archive.RULES}|")
    signatures, markets, stats, rows, early_exclusions = {}, {}, {}, [], []
    frames = defaultdict(list)
    fallback_days, fallback_records = set(), []
    adaptive = adaptive_history.Rosters()
    available, coverage, attribution = Counter(), Counter(), Counter()
    contrasts, matched = Counter(), Counter()
    for name in symbols:
        if monotonic() >= deadline:
            return report
        signature = signature_for(name)
        key = sha256(name.encode()).hexdigest()[:20]
        path = webull / "main-research-cache" / (key + ".json")
        try:
            item = read_json(path, {})
        except ValueError:
            item = {}
        if (not isinstance(item, dict) or item.get("signature") != rules + signature
                or not all(isinstance(item.get(k), list) for k in
                           ("rows", "fallback_days", "fallback_records", "early_exclusions", "adaptive_scans", "opening_frames"))
                or item.get("adaptive_checksum") != adaptive_history.digest(item["adaptive_scans"])
                or item.get("opening_checksum") != adaptive_history.digest(item["opening_frames"])
                or not all(isinstance(item.get(k), dict) for k in (
                    "coverage", "available", "attribution", "moments", "contrasts", "matched"))):
            item = _stock(archive, name, seen.get(name), config, markets, earlier=earlier.get(name))
            if signature_for(name) != signature:
                return report
            item["signature"] = rules + signature
            item["adaptive_checksum"] = adaptive_history.digest(item["adaptive_scans"])
            item["opening_checksum"] = adaptive_history.digest(item["opening_frames"])
            write_json(path, item, compact=True)
            report["recomputed"] += 1
        signatures[name] = signature
        for frame in item["opening_frames"]:
            frames[frame[0]].append(opening_archive.Frame(*frame))
        adaptive.add(item["adaptive_scans"])
        rows.extend(Observation(*r) for r in item["rows"])
        early_exclusions.extend(item["early_exclusions"])
        fallback_days.update(item["fallback_days"])
        fallback_records.extend(item["fallback_records"])
        coverage.update(item["coverage"])
        attribution.update(item["attribution"])
        contrasts.update(item["contrasts"])
        matched.update(item["matched"])
        available.update(item["available"])
        for pair, values in item["moments"].items():
            stats[pair] = [a+b for a, b in zip(stats.get(pair, [0.]*6), values)]
        report["covered"] += 1
    if (info != collection(webull) or symbols != names()
            or any(signature_for(n) != signatures[n] for n in symbols)):
        return report
    known_days = {r.day for r in rows if r.after_sighting}
    discovery, finalists = opening_discovery.compare(rows, early_exclusions, MIN_TRAIN_DAYS)
    training = {}
    profile = opening_archive.report(webull, frames, config, signatures, rules, deadline, training=training)
    if profile["status"] == "measured":
        # Prefer a verified profile to a gap-direction guess. A merged source
        # replaces the whole name even when a conflict leaves no usable row.
        replaced = training["replaced"] | {(r["day"], r["symbol"]) for r in training["additions"]}
        for key, roster in adaptive.rosters.items():
            if key[1] == "main":
                roster[:] = [r for r in roster if (key[0], r["symbol"]) not in replaced]
        adaptive.add(training["additions"])
    else:
        # Do not seal unverified legacy observations while a repair is pending.
        for key in list(adaptive.rosters):
            if key[1] == "main":
                del adaptive.rosters[key]
    report.update(status="measured", _adaptive_scans=adaptive.records(all_names=True),
                  opening_archive=profile,
                  coverage=dict(coverage), feature_count=len(FIELDS), horizons_minutes=list(WINDOWS),
                  opening_discovery=discovery, main_finalists=finalists,
                  availability={k: available[k] for k in FIELDS}, target_attribution=dict(attribution),
                  matched_volume={**dict(matched), "method": "Longest fully printed 15/30/60/120 minute window "
                                  "ending at 09:25 ET versus the median of 3–5 prior matched sessions. Missing "
                                  "bars stay missing. Full premarket relative volume takes precedence."},
                  missed_runners=main_diagnostics.summarize(contrasts),
                  fallback_history=fallback_history.compare(fallback_records, fallback_days,
                                                           info["followup"]["tracked_through"]),
                  opening_comparison=opening_comparison.compare(rows, MIN_TRAIN_DAYS, MIN_TRAIN_SYMBOLS,
                                                                tracked_through=info["followup"]["tracked_through"]),
                  correlated_15m_within_family=_redundant(stats), sides=_study(rows),
                  point_in_time=dict(sides=_study(rows, known_only=True), days=len(known_days),
                                     symbols=len({r.symbol for r in rows if r.after_sighting}),
                                     promotion_eligible=False, min_training_days=MIN_TRAIN_DAYS,
                                     min_training_symbols=MIN_TRAIN_SYMBOLS, cutoff_et="09:25",
                                     setup_labels={"prepop": "bullish accumulation", "predrop": "bearish distribution",
                                                   "rebound": "oversold reversal", "fade": "overextended reversal",
                                                   "up_continuation": "bullish continuation",
                                                   "down_continuation": "bearish continuation",
                                                   "breakout": "break above range", "breakdown": "break below range",
                                                   "turnover_expansion": "expanding dollar volume",
                                                   "turnover_contraction": "contracting dollar volume"},
                                     unavailable=["catalysts", "short_squeeze", "failed_squeeze", "book_liquidity"],
                                     method="Filter by first sighting before ranking. Unknown names and same-day "
                                            "sightings are excluded. The archive remains a selected sample. "
                                            "Each setup nominates independently. Competition compares five setups "
                                            "per side using family votes and volume ties. Turnover measures traded "
                                            "value only. Forecasts use earlier distinct dates for a 30% move, its "
                                            "first direction given a move, and survival of a 10% stop given correct "
                                            "direction. Same-bar opposing moves have unknown direction."),
                  method="Research only. The sides section uses a retrospective universe. One pick per side, model "
                         "and day. Inputs end at 09:25 ET, before the 09:25 candle begins. "
                         "Range comparator uses fixed movement thresholds and gap direction with volume tie-break. "
                         "Combined_with_range retains both thresholds and nonflat gap, assigning side by detector. "
                         "Fixed family votes, no threshold search. Same dates grouped across tickers, expanding fifths "
                         "with final fifth held out. Forecasts require 20 measured days and five tickers. "
                         "Complete 09:30 to close minus five minute paths only. Both touches count as a stop. "
                         "No quotes, borrow, depth, fees or fills. Missing full paths are unmeasured. "
                         "Target attribution counts all in-band complete-path symbol-days by direction.")
    return report
