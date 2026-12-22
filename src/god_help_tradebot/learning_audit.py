"""Independent daily research scheduler, frozen comparisons and admission checks.

All performance comparisons here are observations, never execution proof.
A failed integrity check can withhold I. No check can open a position.
"""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
import json
from math import ceil
from time import monotonic

from . import adaptive_fit as fits, adaptive_history, adaptive_model as model, ranking_runtime
from .finalist_models import TARGET, SIDES
from .locked_validation import _load, _period, _seal, digest
from .schedule import EASTERN, get_trading_session

RULES = "directional-learning-audit-v1"
ARMS = ("original", "simple", "configured", "frozen", "challenger")


def _schedule(payload):
    """Prioritize the weaker coverage stream using counts only, never results."""
    order = []
    for tier in TARGET:
        coverage = payload.get("signal_learning", {}).get(tier, {}).get("coverage", {})
        for side in SIDES:
            side_counts = coverage.get(side, {})
            n = side_counts.get("measured", 0)
            missing = side_counts.get("incomplete", 0)
            total = coverage.get("sealed_sessions", 0) - coverage.get("closed", 0)
            remaining = max(0, model.MIN_DAYS-n)
            # No extrapolation from a handful of scans or a stream with no successes.
            estimate = (ceil(remaining*total/n) if total >= 10 and n >= 3 else None) if remaining else 0
            order.append(dict(tier=tier, side=side, measured=n, incomplete=missing,
                              remaining_minimum=remaining, at_current_pace_sessions=estimate,
                              no_roster=side_counts.get("no_roster", 0), impaired=coverage.get("impaired", 0),
                              next_task="recover_missing" if missing else "watch" if n < model.MIN_DAYS
                              else "validate"))
    return sorted(order, key=lambda r: (r["measured"], -r["incomplete"], r["tier"], r["side"]))


def _plan(folder, tier, now, table, config, through):
    """Precommit once before the next scan. Retain the first supported model as a reference."""
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    start = local.date() - timedelta(days=1) if (
        session and local < session.market_open - timedelta(minutes=30)) else local.date()
    day = _period(start)[0]
    path = folder / ("compare-" + day + ".json")
    if path.exists():
        return _load(path)
    reference = folder / "reference.json"
    if table:
        _seal(reference, dict(through=through, table=table))
    frozen = _load(reference) if reference.exists() else None
    if frozen and (frozen["through"] >= day or not model.valid(frozen["table"], tier)):
        raise ValueError("invalid learning reference")
    if through and through >= day:
        raise ValueError("invalid comparison clock")
    return _seal(path, dict(day=day, tier=tier, created=local.isoformat(), through=through,
                            frozen=frozen["table"] if frozen else None, challenger=table,
                            ranking=getattr(config, tier+"_ranking", 0),
                            text=getattr(config, tier+"_rank_model", "")))


def _choices(slate, plan, tier):
    pairs = [(r["side"], r) for r in slate]
    values = [r.get("persistence") for r in slate]
    slots = dict(original=0, simple=max(range(3), key=values.__getitem__) if None not in values else None)
    for arm in ("frozen", "challenger"):
        slots[arm] = model.choose(plan[arm], pairs) if plan[arm] else None
    strategy = plan["ranking"]
    if strategy == 0:
        slots["configured"] = 0
    elif strategy == 8:
        if not fits.valid_model(plan["text"], tier):
            raise ValueError("invalid configured model")
        prior = json.loads(plan["text"])
        if prior["through"] >= plan["day"]:
            raise ValueError("unavailable configured model")
        slots["configured"] = model.choose(prior["table"], pairs)
    else:
        slots["configured"] = ranking_runtime._winner(tier, datetime.fromisoformat(slate[0]["time"]),
                                                       strategy, plan["text"], pairs)
    return slots


def _compare(folder, tier, days):
    """Compare identical complete candidate slates only. Measure abstentions separately."""
    scores = {side: {arm: Counter() for arm in ARMS} for side in SIDES}
    for saved in days:
        day = saved["day"]
        path = folder / ("compare-" + day + ".json")
        if not path.exists():
            continue
        plan = _load(path)
        created = datetime.fromisoformat(plan["created"])
        session = get_trading_session(date.fromisoformat(day))
        if (not session or created.utcoffset() is None or created >= session.market_open-timedelta(minutes=30)
                or plan["day"] != day or plan["tier"] != tier or plan["through"] and plan["through"] >= day):
            raise ValueError("late or changed forecast")
        for side in SIDES:
            slate = [r for r in saved["rows"] if r["side"] == side]
            if len(slate) != 3:
                continue
            for arm, index in _choices(slate, plan, tier).items():
                counters = scores[side][arm]
                if index is None:
                    counters["abstained"] += 1
                    continue
                chosen, original = slate[index], slate[0]
                hit = chosen["outcome"] == "target"
                counters.update(sessions=1, targets=int(hit), stops=int(chosen["outcome"] == "stop"),
                                changed=int(index != 0), paired_target_delta=int(hit)-int(original["outcome"] == "target"),
                                paired_net_delta=chosen["net_return"]-original["net_return"])
    return scores


def _watch(days, report, comparison, table):
    """Independent checks on date bounds, reports, null behavior and paired deterioration."""
    problems, warnings = [], []
    if bool(table) != all(report["sides"][s]["passed"] for s in SIDES):
        problems.append("fit_disagreement")
    if table and not model.valid(table, report["tier"]):
        problems.append("invalid_fit")
    for side in SIDES:
        info = report["sides"][side]
        observed = {r["day"] for d in days for r in d["rows"] if r["side"] == side}
        if info["days"] > len(observed) or info["held_days"] != max(0, info["days"] - model.WARMUP):
            problems.append(side+"_repeated_observations")
        if info["strongest_null"] >= model.THRESHOLD:
            problems.append(side+"_null_alarm")
        if table and (info["days"] < model.MIN_DAYS or not info["sequential"]["passed"]):
            problems.append(side+"_premature")
        result = comparison[side]["challenger"]
        if result["changed"] >= 10 and result["paired_target_delta"] < 0 and result["paired_net_delta"] < 0:
            problems.append(side+"_paired_regression")
        if any(row["decay"] for row in info["signals"].values()):
            warnings.append(side+"_signal_decay")
    return dict(decision="hold" if problems else "clear", problems=problems, warnings=warnings,
                promotion_eligible=False)


def _coverage(days):
    counts = Counter()
    lanes = {s: {b: Counter() for b in ("first_three", "additional")} for s in SIDES}
    for d in days:
        counts[d["status"]] += 1
        for side, groups in d["coverage"].get("by_direction", {}).items():
            for band, metrics in groups.items():
                lanes[side][band].update({key: metrics[key] for key in ("offered", "measured")})
    for groups in lanes.values():
        for band in groups.values():
            band["missing_rate"] = 1-band["measured"]/band["offered"] if band["offered"] else None
    return dict(sessions=counts, by_direction=lanes)


def _runner_forecast(days):
    """Prior-only chance that a measured trio contains a target. Never score the chosen name with it."""
    output = {}
    for side in SIDES:
        bins = [Counter() for _ in range(3)]
        hits = total = scored = 0
        error = reference = 0.
        latest = None
        for day in days:
            slate = [r for r in day["rows"] if r["side"] == side]
            if len(slate) != 3 or any(r.get("opportunity") is None for r in slate):
                continue
            bucket = min(2, int(sum(r["opportunity"] for r in slate)))
            cell = bins[bucket]
            base = (hits+1)/(total+2)
            forecast = (cell["hits"]+10*base)/(cell["days"]+10)
            actual = int(any(r["outcome"] == "target" for r in slate))
            if total >= model.WARMUP:
                latest = dict(day=day["day"], prior_sessions=total, estimate=forecast, any_target=actual)
                error += (actual-forecast)**2
                reference += (actual-base)**2
                scored += 1
            hits += actual
            total += 1
            cell.update(hits=actual, days=1)
        output[side] = dict(sessions=total, scored=scored, latest=latest, bins=bins,
                            brier_gain=(reference-error)/scored if scored else None)
    return output


def _study(root, data, payload, tier, now, history, deadline, config):
    report, days = fits.collect(root, data, payload, tier, now, history, deadline)
    folder = fits._folder(root, report["plan"], report["methods"], tier)
    primary, auxiliary = fits.sample(days)
    diag = model.diagnostics(primary, tier, auxiliary=auxiliary)
    table = model.fit(primary, tier, auxiliary=auxiliary)
    comparison = _compare(folder, tier, days)
    guard = _watch(days, diag, comparison, table)
    proposal = table if guard["decision"] == "clear" else None
    plan = _plan(folder, tier, now, proposal, config, report["through"])
    counts = Counter()
    first = None
    for saved in days:
        counts.update(set(r["side"] for r in saved["rows"]))
        if first is None and min(counts[s] for s in SIDES) >= model.MIN_DAYS:
            first = saved["day"]
    report.update(diagnostics=diag, coverage=_coverage(days), watchdog=guard, comparison=comparison,
                  auxiliary_rows=len(auxiliary), complete_rows=len(primary), forecast_for=plan["day"],
                  first_possible_cutoff=first, candidate_for_replay=bool(proposal),
                  roster_opportunity=_runner_forecast(days))
    return report, primary, auxiliary


def refresh(root, data, payload, now, campaigns, deadline):
    """Offline only. The oldest label for a date is immutable and cannot be corrected in place."""
    from .recorded_research import _live_config
    config = _live_config(root)
    order = _schedule(payload)
    result = dict(rules=RULES, promotion_eligible=False, tiers={}, schedule=order)
    rows, supplemental = [], []
    history = adaptive_history.replay(root, data, now, deadline=deadline, study=payload["main_research"])
    earlier = history.pop("rows", [])
    result["historical"] = history
    for tier in dict.fromkeys(x["tier"] for x in order):
        try:
            if monotonic() >= deadline:
                raise TimeoutError
            study, primary, auxiliary = _study(root, data, payload, tier, now, earlier, deadline, config)
            rows.extend(primary)
            supplemental.extend(r for r in auxiliary if r["tier"] == tier)
        except TimeoutError:
            study = dict(status="processing", promotion_eligible=False)
        except fits.ERRORS as error:
            study = dict(status="invalid", promotion_eligible=False, error=type(error).__name__)
        result["tiers"][tier] = study
    result["comparisons"] = adaptive_history.diagnostics(rows, trades=campaigns)
    result["additional_observations"] = len(supplemental)
    result["status"] = ("collecting" if all(t["status"] == "collecting" for t in result["tiers"].values())
                        else "incomplete")
    return result


def execution_review(traces):
    """Count actual completed replay trades separately from directional forecasts."""
    from .market_context import FIELDS
    groups = {tier: {side: Counter() for side in SIDES} for tier in TARGET}
    for row in traces:
        if row.get("tier") not in groups or row.get("side") not in SIDES:
            continue
        counts = groups[row["tier"]][row["side"]]
        counts.update(entries=1, targets=int(row.get("realized_target") is True),
                      positive=int(row.get("net_positive") is True),
                      preferred=int(row.get("ranking_preferred") is True))
        counts.update(k for k in FIELDS if (row.get("market") or {}).get(k) is not None)
    return dict(promotion_eligible=False, tiers=groups)


def training_window(plan, verified, main_days, minimum_main, learning):
    """Use the longest common suffix after coverage, preserving all four unseen segments.

    Choose using only calendar, roster coverage and participation. Never read
    scores or model status. Do not try a second window after rankings run.
    """
    if not plan["ok"]:
        return plan
    counts = dict(verified)
    training = plan["training"]
    dates = {item.get("first_possible_cutoff") for item in learning.get("tiers", {}).values()}
    for boundary in sorted((d for d in dates if d in training), reverse=True):
        days = [day for day in training if day > boundary]
        trades = sum(counts[d] for d in days)
        if trades >= plan["required"]["training"] and len(main_days.intersection(days)) >= minimum_main:
            return dict(plan, training=days, trades={**plan["trades"], "training": trades})
    return plan


def summary(parallel, recorded):
    """Publish the same blockers in the execution report and Strategy Lab."""
    result = dict(promotion_eligible=False, execution_days=recorded.get("eligible_days", 0),
                  required_days=recorded.get("required_eligible_days"), tiers={})
    adaptive = parallel.get("adaptive_learning", {})
    result["status"] = adaptive.get("status", "waiting_for_capture")
    for tier, report in adaptive.get("tiers", {}).items():
        sides = report.get("diagnostics", {}).get("sides", {})
        result["tiers"][tier] = dict(status=report["status"], watchdog=report.get("watchdog", {}).get("decision"),
            candidate_for_replay=report.get("candidate_for_replay", False),
            auxiliary_rows=report.get("auxiliary_rows", 0), first_possible_cutoff=report.get("first_possible_cutoff"),
            sides={s: dict(days=item["days"], reasons=item["reasons"], effective=item["effective_contrasts"])
                   for s, item in sides.items()})
    return result
