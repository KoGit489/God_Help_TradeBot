"""Decision-time quality audits. Descriptive only, never an input to promotion."""
from collections import Counter

from . import candidate_quality


def adjusted(score, assessment):
    # A discount must never improve a negative execution score.
    return score - abs(score) * (1 - assessment["multiplier"])


def band(assessment):
    if assessment["defer"]:
        return "deferred"
    if assessment["status"] == "unknown":
        return "unknown"
    if assessment["multiplier"] < 1:
        return "discounted"
    return "accelerating" if assessment["flow"] == "accelerating" else "full"


class Review:
    """Count *evaluations*, not independent samples. Keep only bounded detail."""
    def __init__(self):
        self.groups = {}
        self.latest = {}

    def record(self, tier, rows, observed, before, after):
        # One vote per name and direction on a scan, even with multiple profiles.
        distinct = {}
        for symbol, side, assessment in rows:
            distinct.setdefault((symbol, side), assessment)
        if not distinct:
            return {}
        totals = self.groups.setdefault(tier, dict(scans=0, singletons=0, reranked=0,
                                                   all_deferred=0, by_side={}))
        totals["scans"] += 1
        totals["singletons"] += int(len(distinct) == 1)
        totals["reranked"] += int(after is not None and before != after)
        totals["all_deferred"] += int(after is None)
        sample = []
        for (symbol, side), assessment in distinct.items():
            counts = totals["by_side"].setdefault(side, Counter())
            counts.update(["evaluated", band(assessment), "flow_" + assessment["flow"]])
            if assessment["defer"]:
                self.latest[side] = dict(symbol=symbol, time=observed.isoformat(), **assessment)
            if len(sample) < 6:
                sample.append(dict(symbol=symbol, side=side, band=band(assessment), **{
                    k: assessment[k] for k in ("flow", "remaining_pct", "used_pct", "shortfall_pct")}))
        return dict(rules=candidate_quality.RULES, observed_at=observed.isoformat(), names=len(distinct),
                    before=before, after=after, sample=sample)

    def report(self):
        return dict(rules=candidate_quality.RULES, promotion_eligible=False,
                    unit="distinct name and side per scan, before challenger ranking",
                    tiers=self.groups, latest_deferred=self.latest)


def audit_outcome(groups, candidate, label):
    """Audit first nominations including unpriced paths, never infer a missing outcome."""
    assessment = candidate.get("assessment")
    if not assessment:
        return
    stats = groups.setdefault(candidate["side"], {}).setdefault(band(assessment), Counter())
    stats["nominated"] += 1
    outcome = label["outcome"]
    stats[outcome] += 1
    if outcome != "unmeasured":
        stats["measured"] += 1
        value = label["net_return"]
        stats["positive" if value > 0 else "negative" if value < 0 else "flat"] += 1


def combine(days):
    totals = {}
    for day in days:
        for side, groups in day["coverage"].get("quality_outcomes", {}).items():
            for key, counts in groups.items():
                totals.setdefault(side, {}).setdefault(key, Counter()).update(counts)
    return dict(rules=candidate_quality.RULES, promotion_eligible=False,
                unit="first shadow nomination per symbol, direction and session",
                by_side=totals)
