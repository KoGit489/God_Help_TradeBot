"""Fixed opening challengers, ranked on pre-bell inputs only. No execution authority."""
from __future__ import annotations

from collections import Counter, defaultdict
from statistics import mean
from typing import NamedTuple

from .main_features import SETUPS

RULES = "known-opening-comparison-v1"
MODELS = ("competition", "movement_first", "sparse_history", "short_exhaustion",
          "short_support_break", "expanded")
SIDES = ("long", "short")
BLOCK_DAYS = 10


class Nomination(NamedTuple):
    symbol: str
    side: str
    strength: float
    potential: float | None
    volume: float


def _nominations(rows):
    """Each setup can nominate independently. No label, completion or future price in a rank key."""
    proposals = defaultdict(list)
    for row in rows:
        for name, strength in row.setups:
            side = next((s for s in SIDES if name in SETUPS[s]), None)
            if side is None:
                continue
            pick = Nomination(row.symbol, side, strength, row.potential, row.volume)
            proposals["competition"].append(pick)
            if row.potential is not None:
                proposals["movement_first"].append(pick)
                proposals["expanded"].append(pick)
        if row.potential is None:
            continue
        for name, strength in row.alternatives:
            if name in ("sparse_long", "sparse_short"):
                side, model = name.split("_")[1], "sparse_history"
            elif name in ("short_exhaustion", "short_support_break"):
                side, model = "short", name
            else:
                continue
            pick = Nomination(row.symbol, side, strength, row.potential, row.volume)
            proposals[model].append(pick)
            proposals["expanded"].append(pick)
    return proposals


def _rank(proposals, model, side):
    def key(p):
        # Match the original competition's descending strength/volume/symbol order.
        first = p.potential if model != "competition" else 0
        return first, p.strength, p.volume, p.symbol, p.side

    unique = {}
    for p in sorted(proposals, key=key, reverse=True):
        if side == "joint" or p.side == side:
            unique.setdefault(p.symbol, p)
    return list(unique.values())


def _band(row):
    return "at_or_above_reference" if row.potential >= .5 else "below_reference"


def _forecast(days, minimum, diversity):
    """Frozen by blocks of decision dates. Each day contributes at most one vote per band."""
    history = defaultdict(list)
    tickers = defaultdict(set)
    evaluated = defaultdict(list)
    predictions, folds = {}, []
    dates = sorted(days)
    for offset in range(0, len(dates), BLOCK_DAYS):
        block = dates[offset:offset + BLOCK_DAYS]
        period = dict(start=block[0], end=block[-1], earlier_sessions=offset, bands={})
        for band in ("below_reference", "at_or_above_reference"):
            n, k = len(history[band]), len(tickers[band])
            estimate = ((1 + sum(history[band])) / (2 + n) if n >= minimum and k >= diversity else None)
            period["bands"][band] = dict(training_sessions=n, training_symbols=k, probability=estimate)
        for day in block:
            predictions[day] = {k: v["probability"] for k, v in period["bands"].items()}
            outcomes = defaultdict(list)
            for row in days[day].values():
                if row.potential is None or row.move not in ("long", "short", "none", "ambiguous"):
                    continue
                band = _band(row)
                outcomes[band].append(int(row.move != "none"))
                tickers[band].add(row.symbol)
            for band, labels in outcomes.items():
                history[band].append(mean(labels))
                if offset >= minimum:
                    evaluated[band].append((predictions[day][band], labels))
        if offset >= minimum:
            folds.append(period)
    summary = {}
    for band, sessions in history.items():
        scored = [(p, ys) for p, ys in evaluated[band] if p is not None]
        summary[band] = dict(measured_sessions=len(sessions), scored_sessions=len(scored),
                             withheld_sessions=len(evaluated[band]) - len(scored),
                             predicted=mean(p for p, _ in scored) if scored else None,
                             observed=mean(mean(ys) for _, ys in scored) if scored else None,
                             brier=mean(mean((y-p)**2 for y in ys) for p, ys in scored) if scored else None)
    return predictions, dict(bands=summary, periods=folds)


def _record(day, row, pick, model, rank, predictions):
    outcome = getattr(row, pick.side)
    return dict(day=day, symbol=pick.symbol, side=pick.side, model=model, rank=rank,
                outcome="stop" if outcome == "ambiguous_stop" else outcome,
                ambiguous_stop=outcome == "ambiguous_stop", movement_score=pick.potential,
                movement_probability=predictions[_band(row)] if pick.potential is not None else None)


def _performance(sessions, baseline):
    """Top three is a search diagnostic. Only rank one models a single daily selection."""
    ranks = {}
    for i in range(3):
        entries = [v[i] for v in sessions.values() if len(v) > i]
        counts = Counter(r["outcome"] for r in entries)
        measured = len(entries) - counts["unmeasured"]
        ranks[str(i+1)] = dict(selected=len(entries), complete=measured, unmeasured=counts["unmeasured"],
                               targets=counts["target"], stops=counts["stop"], neither=counts["neither"],
                               ambiguous_stops=sum(r["ambiguous_stop"] for r in entries),
                               target_rate=counts["target"]/measured if measured else None)
    complete = [v for v in sessions.values() if len(v) == 3 and all(r["outcome"] != "unmeasured" for r in v)]
    hit = sum(any(r["outcome"] == "target" for r in row) for row in complete)
    leaders = sum(row[0]["outcome"] == "target" for row in complete)
    pairs = [(v[0]["outcome"], baseline[d][0]["outcome"]) for d, v in sessions.items()
             if v and baseline[d] and v[0]["outcome"] != "unmeasured" and baseline[d][0]["outcome"] != "unmeasured"]
    return dict(days=len(sessions), no_selection=sum(not v for v in sessions.values()), ranks=ranks,
                complete_triples=len(complete), top_three_hits=hit, rank_one_hits_on_triples=leaders,
                top_three_rate=hit/len(complete) if complete else None,
                paired_with_competition=dict(sessions=len(pairs), targets=sum(a == "target" for a, b in pairs),
                                             baseline_targets=sum(b == "target" for a, b in pairs)))


def _attribute(counts, roster, ranked, nominees):
    """Attribute target-before-stop opportunities among previously seen in-band premarket names."""
    placements = {p.symbol: (i, p.side) for i, p in enumerate(ranked, 1)}
    nominated = {(p.symbol, p.side) for p in nominees}
    for row in roster.values():
        for side in SIDES:
            result = counts[side]
            outcome = getattr(row, side)
            if outcome != "target":
                result[outcome] += 1
                continue
            result["targets"] += 1
            rank, chosen = placements.get(row.symbol, (None, None))
            if row.potential is None:
                category = row.potential_basis
            elif (row.symbol, side) not in nominated:
                category = "only_opposite_nominated" if rank else "no_setup"
            elif chosen != side:
                category = "other_side_outranked"
            else:
                category = f"rank_{rank}" if rank <= 3 else "below_top_three"
            result[category] += 1


def known_days(rows):
    """All opening studies share the same point-in-time candidate roster."""
    days = defaultdict(dict)
    for row in rows:
        if not row.after_sighting:
            continue
        if row.symbol in days[row.day] and days[row.day][row.symbol] != row:
            raise ValueError("conflicting opening observations")
        days[row.day][row.symbol] = row
    return days


def compare(rows, minimum=20, diversity=5, *, tracked_through=None):
    """Evaluate only prior-sighting names, never backfill a missing path with the runner-up."""
    days = known_days(rows)
    predictions, forecasts = _forecast(days, minimum, diversity)
    output, records = [], defaultdict(dict)
    tested = set(sorted(days)[minimum:])
    reasons = {side: Counter() for side in SIDES}
    for day in sorted(days):
        roster = days[day]
        proposals = _nominations(roster.values())
        for model in MODELS:
            for side in ("joint", *SIDES):
                ranked = _rank(proposals[model], model, side)
                first = [_record(day, roster[p.symbol], p, model, i, predictions[day])
                         for i, p in enumerate(ranked[:3], 1)]
                if side == "joint":
                    output.extend(first)
                    if day in tested and model == "expanded":
                        _attribute(reasons, roster, ranked, proposals[model])
                if day in tested:
                    records[model, side][day] = first
    comparison = {model: {side: _performance(records[model, side], records["competition", side])
                          for side in ("joint", *SIDES)} for model in MODELS}
    return dict(rules=RULES, promotion_eligible=False, sessions=len(days), session_days=sorted(days),
                tracked_through=tracked_through, out_of_sample_sessions=len(tested),
                movement=forecasts, out_of_sample=comparison, forward_rows=output,
                input_coverage=dict(Counter(r.potential_basis for roster in days.values() for r in roster.values())),
                expanded_target_attribution={s: dict(counts) for s, counts in reasons.items()},
                method="Prior-sighting names with a 09:20 in-band print, frozen at 09:25 ET. The first 20 dates "
                       "are warmup. Rank scores use only observed broad range, 15m range and volume intensity "
                       "relative to predeclared references. Movement probabilities estimate either 30% touch "
                       "regardless of stops. Estimates are frozen for ten dates, using earlier sessions only, "
                       "at least 20 days and five symbols per band, equal date weight and add-one smoothing. "
                       "Competition uses the original five setups per side. Movement_first reorders measured "
                       "nominees. Expanded includes sparse and bearish alternatives. Ties favor signal strength, "
                       "volume then descending symbol and side. Top-three comparisons require three distinct "
                       "complete paths. Only rank one is a selection. All dates including warmup appear in "
                       "forward_rows. Attribution uses the joint expanded ranking on evaluation days. "
                       "Historical bar touches from the open do not establish feasible trades or borrow.")
