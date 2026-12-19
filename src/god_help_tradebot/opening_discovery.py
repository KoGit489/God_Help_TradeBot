"""Opening search diagnostics. No route to orders, selection gates or promotions."""
from __future__ import annotations

from collections import Counter, defaultdict

from .main_features import BEARISH
from .opening_comparison import SIDES, Nomination, _attribute, _nominations, _rank, known_days

RULES = "known-opening-discovery-v1"
WIDTHS = (1, 3, 5, 10, 20, None)
MODELS = ("expanded", "wider_bearish")
GROUPS = ("joint", *SIDES)


def _universe(days, tested, group):
    """All in-band prior sightings before movement, activity or setup requirements."""
    names = set()
    observed = unknown = targets = hit_days = unresolved = complete = complete_hits = 0
    for day in tested:
        missing = hits = 0
        for row in days[day].values():
            names.add(row.symbol)
            observed += 1
            outcomes = (row.long, row.short) if group == "joint" else (getattr(row, group),)
            if "target" in outcomes:
                hits += 1
            elif "unmeasured" in outcomes:
                missing += 1
        unknown += missing
        targets += hits
        hit_days += hits > 0
        if not missing:
            complete += 1
            complete_hits += hits > 0
        elif not hits:
            unresolved += 1
    return dict(days=len(tested), symbols=len(names), symbol_days=observed, measured=observed - unknown,
                unmeasured=unknown, targets=targets, days_with_observed_target=hit_days,
                unresolved_days=unresolved, complete_days=complete, complete_days_with_target=complete_hits,
                complete_day_hit_rate=complete_hits / complete if complete else None)


def _coverage(groups, width, opportunities):
    """Report slate success separately from the fraction of all known runners captured."""
    complete = hits = insufficient = empty = 0
    counts = Counter()
    for group in groups:
        if not group:
            empty += 1
            continue
        selected = group[:width]
        counts.update(selected)
        if width is not None and len(selected) < width:
            insufficient += 1
        elif "unmeasured" not in selected:
            complete += 1
            hits += "target" in selected
    n = sum(counts.values())
    return dict(days=len(groups), no_selection=empty, insufficient_width=insufficient, complete_slates=complete,
                incomplete_paths=len(groups) - empty - insufficient - complete, slates_with_target=hits,
                hit_rate=hits / complete if complete else None, selected=n, measured=n - counts["unmeasured"],
                unmeasured=counts["unmeasured"], targets=counts["target"],
                stops=counts["stop"] + counts["ambiguous_stop"], ambiguous_stops=counts["ambiguous_stop"],
                neither=counts["neither"], known_targets=opportunities,
                target_recall=counts["target"] / opportunities if opportunities else None)


def _specialists(roster, baseline, audit):
    """One vote per name regardless of how many bearish hypotheses overlap."""
    existing = {p.symbol for p in baseline if p.side == "short"}
    additions = []
    for row in roster.values():
        observations = row.bearish or {}
        pick = None
        if row.potential is not None and row.short_strength is not None and any(observations.values()):
            pick = Nomination(row.symbol, "short", row.short_strength, row.potential, row.volume)
            additions.append(pick)
        if audit is None:
            continue
        for name in BEARISH:
            if name not in observations:
                audit[name]["unavailable"] += 1
                continue
            audit[name]["observed"] += 1
            if observations[name]:
                audit[name]["triggered"] += 1
                if pick is not None:
                    audit[name]["nominated"] += 1
                    audit[name]["additional_to_expanded"] += row.symbol not in existing
    return additions


def _finalist(row, pick, group, rank):
    """Attach labels only after freezing rank. Last marks are gross bar proxies."""
    outcome = getattr(row, pick.side)
    mark = row.last_mark if outcome == "neither" else None
    if mark is not None and pick.side == "short":
        mark = -mark
    features = (row.inputs or {}).get(pick.side, {})
    return dict(day=row.day, time=row.decision_at, group=group, rank=rank, symbol=pick.symbol, side=pick.side,
                remaining=features.get("remaining"), safety=features.get("safety"),
                persistence=features.get("persistence"), retention=features.get("retention"),
                outcome="stop" if outcome == "ambiguous_stop" else outcome, net_return=mark, gave_back=None)


def compare(rows, early_exclusions, minimum=20):
    """Fixed opening cohorts, including warmup slates for earlier-only challenger fitting."""
    days = known_days(rows)
    tested = set(sorted(days)[minimum:])
    # Excluded targets are diagnostics only. They must never create a decision date.
    excluded = {side: Counter() for side in SIDES}
    outside = {side: Counter() for side in SIDES}
    for day, side, reason in early_exclusions:
        (excluded if day in tested else outside)[side][reason] += 1
    attribution = {model: {side: Counter() for side in SIDES} for model in MODELS}
    audit = {name: Counter(observed=0, unavailable=0, triggered=0, nominated=0, additional_to_expanded=0)
             for name in BEARISH}
    labels = defaultdict(list)
    singles = defaultdict(list)
    finalists = []
    for day in sorted(days):
        roster = days[day]
        baseline = _nominations(roster.values())["expanded"]
        shorts = _specialists(roster, baseline, audit if day in tested else None)
        if day in tested:
            for name in BEARISH:
                eligible = [p for p in shorts if roster[p.symbol].bearish.get(name)]
                first = _rank(eligible, "wider_bearish", "short")[:1]
                singles[name].append([roster[p.symbol].short for p in first])
        for model, proposals in (("expanded", baseline), ("wider_bearish", baseline + shorts)):
            for group in GROUPS:
                ranked = _rank(proposals, model, group)
                if model == "expanded" or group == "short":
                    label = group if model == "expanded" else "bearish"
                    finalists.extend(_finalist(roster[p.symbol], p, label, i)
                                     for i, p in enumerate(ranked[:3], 1))
                if day in tested:
                    labels[model, group].append([getattr(roster[p.symbol], p.side) for p in ranked])
                    if group == "joint":
                        _attribute(attribution[model], roster, ranked, proposals)

    universe = {group: _universe(days, tested, group) for group in GROUPS}
    opportunities = {s: universe[s]["targets"] + excluded[s]["missing_0920"]
                     + excluded[s]["preopen_out_of_band"] for s in SIDES}
    opportunities["joint"] = universe["joint"]["targets"] + sum(
        excluded[s]["missing_0920"] + excluded[s]["preopen_out_of_band"] for s in SIDES)
    coverage = {
        model: {group: {str(k) if k else "all": _coverage(labels[model, group], k, opportunities[group])
                        for k in WIDTHS} for group in GROUPS}
        for model in MODELS
    }
    specialists = {name: {**counts, "rank_one": _coverage(singles[name], 1, opportunities["short"])}
                   for name, counts in audit.items()}
    report = dict(
        rules=RULES, promotion_eligible=False, sessions=len(days), warmup=minimum, out_of_sample_sessions=len(tested),
        observed_universe=universe, coverage=coverage, bearish_specialists=specialists, prior_sighting_targets=opportunities,
        excluded_before_ranking={k: dict(v) for k, v in excluded.items()},
        excluded_outside_evaluation_dates={k: dict(v) for k, v in outside.items()},
        joint_attribution={m: {s: dict(v) for s, v in counts.items()} for m, counts in attribution.items()},
        unavailable=["short_interest", "borrow", "squeeze", "spread", "depth", "executions"],
        method="Same evaluation dates and prior sightings as the locked opening comparison. Observed universe "
               "includes every in-band 09:20 print before volume, movement or setup tests. Its joint count "
               "accepts either direction once per name, measuring discovery only. Unresolved days have no "
               "observed target and missing paths. Ranked hit rate requires "
               "the requested number of distinct names and all paths measured. All uses every nominee. "
               "Recall counts measured target-before-stop names even in partial slates, divided by all measured "
               "prior-sighting targets on these dates including missing or out-of-band premarket prints. "
               "Unknown, same-day and future sightings are excluded. Widened shorts add eight independent "
               "tests to expanded, with the same movement and family ranking. Overlap gives no extra votes. "
               "Relative weakness needs matched SPY and QQQ returns. Selling acceleration uses down-candle "
               "volume. No price pattern verifies a squeeze or ability to short. Only rank one represents a pick.",
        finalist_method="Expanded joint and side rankings plus widened shorts, all frozen at 09:25 ET. "
                        "Last 15 completed minutes measure adverse excursion relative to stop, directional "
                        "closes and signed volume, range position and VWAP alignment. Remaining movement "
                        "compares prior median range less directional extension with target. Missing inputs "
                        "stay unknown. Use the opening bar's open and complete paths only. Same-bar ties "
                        "count as stops. For neither, gross return uses the last full M5 close at 15:55 ET "
                        "or 12:55 ET on half days. Executable profit giveback is unknown.",
    )
    return report, finalists
