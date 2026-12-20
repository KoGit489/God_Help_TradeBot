"""Diagnostic measurements on sealed prospective trials. No model selection or refitting."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from itertools import combinations
from math import isfinite, sqrt
from statistics import fmean

from .finalist_comparison import predict
from .finalist_models import ARMS, FEATURES, SIDES, TARGET
from .locked_validation import BLOCK, _load, digest
from .ranking_fit import _source
from .reach_study import _prints
from .schedule import get_trading_session
from .selection_signals import BENCHMARKS, SelectionArchive


def _lane(row):
    if not row:
        return "no_fill"
    return ("main_" if row["main"] else "fallback_") + row["direction"]


def transitions(state):
    """Pair recorded outcomes by date. Never combine a stress repeat or training row with unseen days."""
    from .ranking_evidence import _hit, _rows

    result = dict(promotion_eligible=False, status="collecting", stages={})
    previous = ""
    try:
        stages = [("walk_forward", state.get("walk_forward", []))]
        for stage in ("holdout", "shadow"):
            if state.get(stage) and state[stage].get("days"):
                stages.append((stage, [state[stage]]))
        for stage, parts in stages:
            changes, lost, added = defaultdict(Counter), 0, 0
            for part in parts:
                baseline, candidate = part["baseline"], part["candidate"]
                left, right = _rows(baseline), _rows(candidate)
                days = sorted(baseline["by_day"])
                if (not days or days[0] <= previous or days != sorted(candidate["by_day"])
                        or not part["days"] or part["days"] != sorted(set(part["days"]))
                        or not set(part["days"]).issubset(days)):
                    raise ValueError("unpaired recorded dates")
                previous = days[-1]
                for day in days:
                    before, after = left.get(day), right.get(day)
                    if date.fromisoformat(day).isoformat() != day:
                        raise ValueError("invalid replay day")
                    lost += bool(before and not after)
                    added += bool(after and not before)
                    counts = changes[_lane(before) + "_to_" + _lane(after)]
                    counts["dates"] += 1
                    counts["baseline_targets"] += bool(before and _hit(before))
                    counts["candidate_targets"] += bool(after and _hit(after))
                    counts["net_change"] += (candidate["by_day"][day]["net_pnl"] -
                                             baseline["by_day"][day]["net_pnl"])
                    if not isfinite(counts["net_change"]):
                        raise ValueError("nonfinite replay result")
            if changes:
                result["stages"][stage] = dict(lost_dates=lost, added_dates=added,
                                              matrix={k: dict(v) for k, v in changes.items()})
        if previous:
            result["status"] = "observed"
        return result
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError, IndexError):
        return dict(promotion_eligible=False, status="unverified")


def _regime(archive, day):
    """Retrospective context only. Six *completed* common pre-open M5 intervals."""
    bell = get_trading_session(date.fromisoformat(day)).market_open
    start = bell - timedelta(minutes=30)
    series = []
    ranges = []
    for name in BENCHMARKS:
        bars = list(_prints(*archive._load(name), start, bell).values())
        if len(bars) != 6:
            return "unknown"
        ranges.append(max(b[1] for b in bars) / min(b[2] for b in bars) - 1)
        series.append([b[3] / bars[0][0] - 1 for b in bars])
    middle, end = (fmean(s[i] for s in series) for i in (2, 5))
    width = fmean(ranges)
    if width >= .02:
        return "exceptional"
    if width <= .0025:
        return "quiet"
    if middle * (end - middle) < 0 and min(abs(middle), abs(end - middle)) >= .0025:
        return "reversing"
    if abs(end) >= .6 * width:
        return "trending_up" if end > 0 else "trending_down"
    return "volatile" if width >= .0075 else "mixed"


def _probabilities(pairs):
    # One vote per date within each bin. Dates can appear in more than one bin.
    if not pairs:
        return dict(dates=0, candidates=0, brier=None, predicted=None, observed=None)
    dates = defaultdict(list)
    for day, p, hit in pairs:
        dates[day].append((p, hit, (p - hit)**2))
    scores = [tuple(map(fmean, zip(*batch))) for batch in dates.values()]
    predicted, observed, brier = map(fmean, zip(*scores))
    return dict(dates=len(dates), candidates=len(pairs), brier=brier, predicted=predicted, observed=observed)


def _calibration(pairs):
    bins = defaultdict(list)
    for row in pairs:
        if not 0 <= row[1] <= 1:
            raise ValueError("invalid probability")
        bins[str(min(4, int(5 * row[1])))].append(row)
    return dict(_probabilities(pairs), fifths={k: _probabilities(v) for k, v in sorted(bins.items())})


def _corr(slates, a, b):
    # Center features within each day's three alternatives to remove common day effects.
    x2 = y2 = xy = 0.
    count = equal = 0
    for rows in slates:
        if any(r.get(k) is None for r in rows for k in (a, b)):
            continue
        x, y = ([r[k] for r in rows] for k in (a, b))
        mx, my = fmean(x), fmean(y)
        count += 1
        equal += x.index(max(x)) == y.index(max(y))
        for u, v in zip(x, y):
            x2 += (u - mx)**2
            y2 += (v - my)**2
            xy += (u - mx) * (v - my)
    corr = xy / sqrt(x2 * y2) if x2 and y2 else None
    return dict(dates=count, same_first=equal, correlation=corr,
                potential_overlap=count >= BLOCK and corr is not None and abs(corr) >= .9)


def _pick(features, fields):
    return max(range(len(features)), key=lambda i: sum(features[i][k] for k in fields))


def _difference(pairs):
    if not pairs:
        return dict(dates=0, changed=0, added_targets=0, lost_targets=0, net_return_delta=None)
    return dict(dates=len(pairs), changed=sum(a["rank"] != b["rank"] for a, b in pairs),
                added_targets=sum(b["outcome"] == "target" != a["outcome"] for a, b in pairs),
                lost_targets=sum(a["outcome"] == "target" != b["outcome"] for a, b in pairs),
                net_return_delta=fmean(b["net_return"] - a["net_return"] for a, b in pairs))


def _contribution(batches):
    """Fixed equal-weight reference vs leaving each feature out. No parameter search."""
    pairs = {k: defaultdict(list) for k in FEATURES}
    for block, rows in batches:
        inputs = [{k: r.get(k) for k in FEATURES} for r in rows]
        if any(None in f.values() for f in inputs):
            continue
        full = _pick(inputs, FEATURES)
        for field in FEATURES:
            other = _pick(inputs, [k for k in FEATURES if k != field])
            pairs[field][block].append((rows[other], rows[full]))
    report = {}
    for field, groups in pairs.items():
        results = [_difference(group) for group in groups.values()]
        report[field] = dict(_difference([row for group in groups.values() for row in group]),
                             measured_blocks=len(results),
                             blocks_improving_targets_and_net=sum(
                                 r["added_targets"] > r["lost_targets"] and r["net_return_delta"] > 0 for r in results))
    return report


def _study(records, group, regimes):
    all_slates, complete, predictions = [], [], []
    contests, by_regime = defaultdict(list), defaultdict(Counter)
    counts = Counter()
    for number, record in records:
        rows = [r for r in record["rows"] if r["group"] == group]
        counts["observed"] += bool(rows)
        if len(rows) != 3:
            continue
        all_slates.append(rows)
        result = record["predictions"][group]
        picks = result["picks"]
        divergent = len(set(picks.values())) > 1
        counts["disagreements"] += divergent
        counts["all_voted"] += len(picks) == len(ARMS)
        stats = by_regime[regimes[record["day"]]]
        stats["nominated"] += 1
        if any(r["outcome"] == "unmeasured" or r["net_return"] is None for r in rows):
            continue
        stats["complete"] += 1
        stats["first_targets"] += rows[0]["outcome"] == "target"
        stats["any_target"] += any(r["outcome"] == "target" for r in rows)
        counts["measured_disagreements"] += divergent
        complete.append((number, rows))
        for row, estimate in zip(rows, result["forecasts"]):
            if "target" in estimate:
                predictions.append((record["day"], estimate["target"], row["outcome"] == "target"))
        for a, b in combinations(sorted(picks), 2):
            if picks[a] != picks[b]:
                contests[a + "_vs_" + b].append((rows[picks[a]-1], rows[picks[b]-1]))
    return dict(scheduled=len(records), observed=counts["observed"], triples=len(all_slates),
                complete=len(complete), disagreements=counts["disagreements"],
                measured_disagreements=counts["measured_disagreements"], all_voted=counts["all_voted"],
                disagreement_results={k: _difference(v) for k, v in contests.items()},
                redundancy={a + "/" + b: _corr(all_slates, a, b) for a, b in combinations(FEATURES, 2)},
                contributions=_contribution(complete), target_calibration=_calibration(predictions),
                market={label: dict(row) for label, row in by_regime.items()})


def _records(root, report, tier, check):
    """Read only already sealed blocks, including empty dates. Withhold partial blocks."""
    directory, plan, blocks, _ = _source(root, report, tier)
    records = []
    for number, block in enumerate(blocks, 1):
        if not block["complete"]:
            break
        check()
        frozen = _load(directory / f"block-{number:05d}.json")
        if frozen["tier"] != tier or frozen["plan"] != digest(plan) or len(frozen["dates"]) != BLOCK:
            raise ValueError("changed finalist plan")
        days = []
        for key in frozen["dates"]:
            if date.fromisoformat(key).isoformat() != key:
                raise ValueError("invalid date")
            row = _load(directory / (key + ".json"))
            if (row["day"] != key or row["block"] != digest(frozen)
                    or row["predictions"] != predict(row["rows"], frozen["model"])):
                raise ValueError("revised finalist forecasts")
            days.append(row)
        if block["digest"] != digest([frozen, days]):
            raise ValueError("changed finalist evidence")
        records.extend((number, r) for r in days)
    return records


def paper_target(trade):
    return trade["trigger"] == "take_profit_order" and trade["realized_pct"] >= 100 * TARGET[trade["tier"]]


def _contexts(root, check):
    """Compute at most one retrospective label per date for both paper and shadow."""
    webull = root / "webull"
    archive = SelectionArchive(webull / "bars", check, supplemental=webull / "forward-bars",
                               backfill=webull / "backfill-bars", tracking=webull / "tracking/backfill-bars")
    regimes = {}

    def label(day):
        if day not in regimes:
            check()
            try:
                regimes[day] = _regime(archive, day)
            except (ValueError, KeyError, AttributeError, TypeError, ArithmeticError, OSError):
                check()
                regimes[day] = "unknown"
        return regimes[day]

    return label


def review(root, report, check, campaigns=None):
    """Describe the observed four directional groups. Do not produce any promotable ranking."""
    label = _contexts(root, check)
    paper, result = defaultdict(lambda: defaultdict(Counter)), {}
    for day, trade in (campaigns or {}).items():
        context = paper[trade["tier"] + "_" + trade["side"]][label(day)]
        context["sessions"] += 1
        context["targets"] += paper_target(trade)
        context["stops"] += trade["trigger"] == "broker_stop_exit"
        context["positive_closes"] += trade["trigger"] == "closing_minute" and trade["realized_pct"] > 0
    for tier in ("main", "fallback"):
        if report["forward"][tier]["status"] != "collecting":
            result[tier] = dict(status=report["forward"][tier]["status"])
            continue
        records = _records(root, report, tier, check)
        regimes = {r["day"]: label(r["day"]) for _, r in records if r["rows"]}
        result[tier] = dict(status="measured" if records else "collecting",
                            sides={side: _study(records, side, regimes) for side in SIDES})
    return dict(promotion_eligible=False, tiers=result,
                paper_context={k: {regime: dict(v) for regime, v in groups.items()} for k, groups in paper.items()},
                method="Shadow outcomes use complete precommitted blocks only. Paper counts are separate. "
                       "All three shadow paths required for outcome comparisons. "
                       "Each contribution compares a fixed equal-weight score with the named component removed. "
                       "Pairwise disagreements show the second arm versus the first. Five 20-point forecast bands "
                       "are numbered 0 to 4, weighted equally by day within band. Context uses both SPY and QQQ "
                       "from 09:00 to 09:30 ET on retrospective M5 bars. Descriptive only, no model selection.")
