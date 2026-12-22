"""Non-voting audits of fixed-clock inputs, recovered data and rejected observations."""
from __future__ import annotations

from collections import Counter, defaultdict
from statistics import mean

from .locked_validation import _load, _seal, digest
from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
from .selection_review import adjusted

SIDES = ("long", "short")
MEASURED = ("target", "stop", "neither")
RULES = "historical-cohorts-v1"


def states(rows):
    """Keep both potential labels so a changed direction cannot relabel an old pick."""
    result = {}
    for r in rows:
        if r["source"] != "09:25" or r["delayed"]:
            continue
        name = r["symbol"]
        if name in result:
            raise ValueError("duplicate fixed observation")
        result[name] = dict(cohort=r["cohort"], side=r["side"] or r["gap_side"],
                            profile=r["profile"], gap=r["gap_side"], open_source=r["open_source"],
                            exclusion=r["exclusion"], prior=r["prior_range"], pre=r["premarket_range"],
                            average=r["average_volume"], volume=r["volume"], price=r["price"],
                            opening=r["open_price"], change=r["change_percent"],
                            **{side: r["labels"][side]["result"] for side in SIDES})
    return result


def _membership(row):
    if row and row["cohort"] in ("eligible", "range_only") and row["side"] in SIDES:
        return row["cohort"], row["side"]
    return None


def _reason(old, new, missing):
    if not new:
        return missing or "outside_profile_and_range"
    if not old:
        return "newly_observable"
    for key, cause in (("prior", "prior_range"), ("pre", "premarket_range"), ("average", "average_volume"),
                       ("volume", "premarket_volume"), ("opening", "continuation_open"),
                       ("change", "gap"), ("price", "mark")):
        if old[key] != new[key]:
            return cause
    return new["exclusion"] or "other_profile_input"


def compare(before, after, missing):
    """Compare a union of ticker-days, never two unrelated headline totals."""
    counts = Counter()
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        prior, current = _membership(old), _membership(new)
        if not (prior or current):
            continue
        counts["union"] += 1
        if prior and current:
            counts["retained"] += 1
        if old and new and prior and old[prior[1]] != new[prior[1]]:
            counts["label_revised"] += 1
            counts[f"label/{prior[1]}/{old[prior[1]]}/{new[prior[1]]}"] += 1
        if prior == current:
            if old["profile"] != new["profile"]:
                counts["same_side_profile_changed"] += 1
            continue
        counts["changed"] += 1
        reason = _reason(old, new, missing.get(name))
        counts["reason/"+reason] += 1
        for action, state, member in (("lost", old, prior), ("gained", new, current)):
            if member:
                cohort, side = member
                counts[f"{action}/{cohort}/{side}/{state[side]}"] += 1
    return counts


def journal(folder, day, item):
    """Seal distinct complete snapshots. Resumed work and repeats are not revisions."""
    path = folder / "revisions" / day
    current = states(item["rows"])
    signature = digest([RULES, day, current])
    last = max(path.glob("????????.json"), default=None)
    previous = _load(last) if last else None
    counts = Counter()
    if previous:
        if (previous["day"] != day or previous["rules"] != RULES
                or previous["signature"] != digest([RULES, day, previous["states"]])):
            raise ValueError("invalid historical revision")
        counts.update(previous["counts"])
        if previous["signature"] == signature:
            return counts
        counts.update(compare(previous["states"], current, item["missing"]))
        counts["distinct_revisions"] += 1
    elif not current:
        return counts
    version = int(last.stem)+1 if last else 1
    receipt = _seal(path / f"{version:08d}.json", dict(
        day=day, rules=RULES, previous=previous["signature"] if previous else None,
        signature=signature, states=current, counts=counts, promotion_eligible=False))
    if receipt["signature"] != signature or receipt["day"] != day:
        raise ValueError("concurrent historical revision")
    return receipt["counts"]


def attrition(frames, rows, merged):
    """Look at *all* known, in-band fixed frames, including both failed gates.

    Count each hypothetical direction independently. Side-specific denominators
    also include names that actually qualified in the opposite direction.
    """
    frozen = {r["symbol"]: r for r in rows if r["source"] == "09:25"}
    counts = Counter()
    for frame in frames:
        if frame.clock != -5:
            continue
        name = frame.symbol
        source = "merged_partition" if name in merged else "legacy"
        row = frozen.get(name)
        if frame.prior is None:
            gate = "unknown_range"
        elif frame.prior < REACH_MIN_PRIOR_RANGE:
            gate = "prior_range"
        elif (frame.high/frame.low-1)*100 < REACH_MIN_PREMARKET_RANGE:
            gate = "premarket_range"
        else:
            gate = None
        for side, event in zip(SIDES, frame.labels):
            if gate:
                reason = gate
            elif not row or row["cohort"] != "eligible":
                reason = (row or {}).get("exclusion") or "profile_gate"
            elif row["side"] != side:
                reason = "opposite_profile"
            else:
                reason = "admitted"
            counts[f"{source}/{side}/{event[0]}/{reason}"] += 1
    return counts


def _rates(values):
    result = dict(values)
    result["change_fraction"] = values["changed"]/values["union"] if values["union"] else None
    return result


def summary(recovery, revisions, exclusions):
    totals = defaultdict(Counter)
    for key, n in exclusions.items():
        source, side, outcome, reason = key.split("/")
        for origin in ("all", source):
            group = totals[f"{origin}/{side}/{outcome}"]
            group["observed"] += n
            group[reason] += n
    for group in totals.values():
        group["excluded_fraction"] = 1 - group["admitted"]/group["observed"]
    return dict(rules=RULES, promotion_eligible=False, recovery=_rates(recovery),
                revisions=_rates(revisions), attrition=dict(totals),
                method="09:25 ET. Recovery compares the same rules before and after merging each affected "
                       "ticker-day. Revisions compare consecutive distinct sealed views. Change means "
                       "entering, leaving or switching population or direction, over the union qualified "
                       "in either view. Reasons identify a changed input, not a proven cause. Exclusions "
                       "are conditional on known in-band frames, by outcome and direction. Never add sides "
                       "or count a missing/ambiguous label as a stop.")


def benchmark(groups):
    """Freeze selections before checking labels. One contribution per date within each pool."""
    history = defaultdict(list)
    for (day, tier, side, minute, population), roster in sorted(groups.items()):
        key = f"{tier}/{population}/{side}"
        # Match the first fixed-clock roster used by auxiliary fitting.
        if history[key] and history[key][-1][0] == day:
            continue
        history[key].append((day, roster))
    results = {}
    for key, days in history.items():
        stats, sources = Counter(), Counter()
        bands = defaultdict(Counter)
        hits = error = 0.
        for day, group in days:
            # Rank using only pre-decision fields. A missing first label
            # cannot be replaced with a measured runner-up.
            survivors = [r for r in group if not r.get("quality", {}).get("defer", False)]
            alternative = min(survivors, key=lambda r: (
                r["strategy"] == "participation", -adjusted(r["score"], r.get("quality") or {"multiplier": 1.}),
                r["rank"]), default=None)
            leader = group[0]
            stats["dates"] += 1
            stats["original/"+leader["outcome"]] += 1
            if alternative is None:
                stats["deferred_roster"] += 1
            else:
                stats["adjusted/"+alternative["outcome"]] += 1
                if alternative != leader:
                    stats["changed_leader"] += 1
                if leader["outcome"] in MEASURED and alternative["outcome"] in MEASURED:
                    stats["paired"] += 1
                    stats["paired_original_targets"] += int(leader["outcome"] == "target")
                    stats["paired_adjusted_targets"] += int(alternative["outcome"] == "target")
            values, by_band = [], defaultdict(list)
            for row in group:
                label = row["outcome"]
                quality = row.get("quality", {})
                status = quality.get("status", "unknown")
                room = quality.get("remaining_pct")
                band = ("unknown" if room is None else "exhausted" if room == 0 else
                        "below_target" if room < quality["target_pct"] else "at_least_target")
                stats[f"{status}/{label}"] += 1
                sources[row.get("bar_source", "legacy")+"/"+label] += 1
                bands[band][label] += 1
                if label in MEASURED:
                    values.append(int(label == "target"))
                    by_band[band].append(values[-1])
            if values:
                n = stats["measured_dates"]
                estimate = (hits+1)/(n+2)
                if n >= 10:
                    error += mean((v-estimate)**2 for v in values)
                    stats["scored_dates"] += 1
                for band, outcomes in by_band.items():
                    group_stats = bands[band]
                    dates = group_stats["measured_dates"]
                    expected = (group_stats["daily_targets"]+1)/(dates+2)
                    if dates >= 10:
                        group_stats["scored_dates"] += 1
                        # Match both errors to precisely the same dates and labels.
                        group_stats["brier"] += mean((v-expected)**2 for v in outcomes)
                        group_stats["baseline_brier"] += mean((v-estimate)**2 for v in outcomes)
                    group_stats["daily_targets"] += mean(outcomes)
                    group_stats["measured_dates"] += 1
                hits += mean(values)
                stats["measured_dates"] += 1
                stats["measured_names"] += len(values)
        for band in bands.values():
            n = band["scored_dates"]
            for field in ("brier", "baseline_brier"):
                band[field] = band[field]/n if n else None
            band["target_rate"] = band.pop("daily_targets", 0.)/band["measured_dates"] if band["measured_dates"] else None
        results[key] = dict(stats, sources=dict(sources), remaining_distance=dict(bands),
                            prior_estimate=(hits+1)/(stats["measured_dates"]+2) if stats["measured_dates"] else None,
                            brier=error/stats["scored_dates"] if stats["scored_dates"] else None)
    return dict(groups=results, rules=RULES, promotion_eligible=False,
                method="Separate profile and range-only populations. Fixed original vs quality-adjusted "
                       "rank on the first observed roster. Deferral and censoring are explicit. Prior-date "
                       "target estimates give each date one vote and start Brier scoring after ten dates. "
                       "Fixed distance bands compare with the population prior on matching dates only. "
                       "Retrospective bar proxies only. No fills, promotion credit or intrapoll acceleration.")
