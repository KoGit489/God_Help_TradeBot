"""Paired diagnostics on the frozen top three. Incomplete paths never become a substitute pick."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import comb
from statistics import mean

from .finalist_models import ARMS, MAX_WEIGHT, MIN_SYMBOLS, TARGET, _response, choose

GROUPS = {"main": ("joint", "long", "short", "bearish"), "fallback": ("joint", "long", "short")}
POST = ("post_joint", "post_long", "post_short")
FAMILY = (len(ARMS) - 1) * sum(map(len, GROUPS.values()))


def predict(rows, model):
    grouped = defaultdict(list)
    for r in rows:
        grouped[r["group"]].append(r)
    results = {}
    for group, slate in grouped.items():
        if len(slate) == 3:
            # Whitelist pre-decision attributes. Even the presence of an outcome
            # or a closing quote is invisible to the ranking step.
            features = [{k: r.get(k) for k in ("rank", "side", "remaining", "safety", "persistence", "retention")}
                        for r in slate]
            results[group] = choose(features, model)
    return results


def _drawdown(returns):
    value = peak = 1.
    worst = 0.
    for net in returns:
        value *= max(0., 1 + net)
        peak = max(peak, value)
        worst = max(worst, 1 - value / peak)
    return worst


def _paired(pairs, period):
    """First-touch outcomes on common sessions. Cash comparisons use untrimmed after-cost returns."""
    gained = lost = 0
    for a, b in pairs:
        gained += b["outcome"] == "target" and a["outcome"] != "target"
        lost += b["outcome"] != "target" and a["outcome"] == "target"
    n = gained + lost
    report = dict(paired=len(pairs), gained=gained, lost=lost, ties=len(pairs)-n,
                  baseline_targets=sum(a["outcome"] == "target" for a, b in pairs),
                  targets=sum(b["outcome"] == "target" for a, b in pairs),
                  stops=sum(b["outcome"] == "stop" for a, b in pairs),
                  baseline_stops=sum(a["outcome"] == "stop" for a, b in pairs),
                  switches=sum(a["rank"] != b["rank"] for a, b in pairs))
    if period:
        # One-sided exact paired sign diagnostic. Spend 1/(k*(k+1)) of
        # the family budget per scheduled block, including empty blocks.
        raw = sum(comb(n, k) for k in range(gained, n + 1)) / 2**n
        report["adjusted_tail"] = min(1., raw * FAMILY * period * (period + 1))
        names = Counter(b["symbol"] for _, b in pairs)
        report["diverse"] = len(names) >= MIN_SYMBOLS and max(names.values()) <= MAX_WEIGHT * len(pairs)
        if pairs and all(r.get("net_return") is not None for pair in pairs for r in pair):
            base, arm = ([pair[i]["net_return"] for pair in pairs] for i in (0, 1))
            report.update(baseline_net_mean=mean(base), net_mean=mean(arm), drawdown=_drawdown(arm),
                          baseline_drawdown=_drawdown(base))
    return report


def compare(records, tier, group, *, period=None):
    """Count one decision per day. Require all paths for paired results, report all abstentions."""
    totals, pairs, errors = Counter(), defaultdict(list), defaultdict(list)
    ranks = [Counter() for _ in range(3)]
    for record in records:
        slate = [r for r in record["rows"] if r["group"] == group]
        totals["available"] += bool(slate)
        if len(slate) != 3:
            continue
        totals["slates"] += 1
        result = record["predictions"][group]
        for arm in result["picks"]:
            totals[arm] += 1
        if any(row["outcome"] == "unmeasured" for row in slate):
            continue
        totals["complete"] += 1
        totals["any_target"] += any(row["outcome"] == "target" for row in slate)
        for counter, row in zip(ranks, slate):
            counter[row["outcome"]] += 1
        for arm, rank in result["picks"].items():
            pairs[arm].append((slate[0], slate[rank-1]))
        daily = defaultdict(list)
        for row, estimates in zip(slate, result["forecasts"]):
            for field, value in estimates.items():
                actual = _response(row, field, TARGET[tier])
                if actual is not None:
                    daily[field].append((value, actual))
        for field, items in daily.items():
            errors[field].append((mean(v for v, _ in items), mean(y for _, y in items),
                                  mean((v - y)**2 for v, y in items)))
    arms = {}
    for key in ARMS:
        result = _paired(pairs[key], period)
        result.update(predicted=totals[key], abstained=totals["slates"] - totals[key])
        if period:
            # Conservative review screen only. This is never a promotion gate.
            result["review_pass"] = bool(
                result["paired"] == totals["slates"] == len(records) and result["diverse"]
                and result["adjusted_tail"] <= .05 and result["stops"] <= result["baseline_stops"]
                and "net_mean" in result and result["net_mean"] > max(0., result["baseline_net_mean"])
                and result["drawdown"] <= result["baseline_drawdown"])
        arms[key] = result
    calibration = {}
    for field, items in errors.items():
        predicted, actual, error = zip(*items)
        calibration[field] = dict(days=len(items), predicted=mean(predicted), observed=mean(actual),
                                  mean_squared_error=mean(error))
    return dict(roster_days=totals["available"], top_three=totals["slates"], complete=totals["complete"],
                unmeasured=totals["slates"] - totals["complete"], any_target=totals["any_target"],
                ranks=[dict(c) for c in ranks], arms=arms, forecast_checks=calibration)
