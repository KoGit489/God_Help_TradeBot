"""Prospective execution checks and diagnostics. No diagnostic can publish a candidate."""
from collections import Counter, defaultdict
from datetime import date, datetime
from functools import lru_cache
from math import ceil, comb, fsum, isfinite, log2
import json
from random import Random

from .schedule import EASTERN


def clusters(parts, seed):
    """One block per ISO week. Keep losing days and zero-trade days in their blocks."""
    from .recorded_history import paired_bootstrap
    grouped = defaultdict(list)
    seen = set()
    for part in parts:
        a, b = (part[k]["by_day"] for k in ("baseline", "candidate"))
        if a.keys() != b.keys() or seen.intersection(a):
            return {"passed": False, "reason": "unpaired or reused dates"}
        seen.update(a)
        for day in sorted(a):
            delta = float(b[day]["net_pnl"]) - float(a[day]["net_pnl"])
            if not isfinite(delta):
                return {"passed": False, "reason": "invalid outcome"}
            grouped[date.fromisoformat(day).isocalendar()[:2]].append(delta)
    blocks = [fsum(grouped[key]) for key in sorted(grouped)]
    bound = paired_bootstrap(blocks, "weeks-" + seed)
    remainder = fsum(blocks) - max(blocks, default=0)
    return dict(weeks=len(blocks), without_best_week=remainder, block_bootstrap=bound,
                passed=len(blocks) >= 3 and remainder > 0 and bound["lower"] > 0)


def _count(value):
    return value if type(value) is int and value >= 0 else 0


def forecast(state, replay=None):
    """Count unique recorded sessions. No extrapolation at unknown or zero rates."""
    from .research import RECORDED_MINIMUMS as q, RECORDED_GATES as gates, MIN_MAIN_TRADES
    from .recorded_research import FOLDS
    from .ranking_evidence import SHADOW_PAIRS
    recorded = state.get("recorded") or {}
    shadow = state.get("shadow") or {}
    required = q["training"] + FOLDS * q["validation"] + q["holdout"]
    completed = _count(recorded.get("completed_days"))
    eligible = _count(recorded.get("eligible_days"))
    verified = _count(recorded.get("verified_days"))
    have = _count(recorded.get("baseline_trades"))
    issued = bool(state.get("window") and state.get("baseline_training"))
    ranking = state.get("ranking_tier")
    rows = (replay or {}).get("logger_evidence", {}).get("rows", [])
    counts = Counter(("main" if row["main"] else "fallback", row["direction"]) for row in rows)
    n = len((replay or {}).get("by_day", {}))
    stages = {}
    def add(stage, current, needed, numerator, denominator):
        remaining = max(0, needed - current)
        estimate = 0 if not remaining else ceil(remaining * denominator / numerator) if numerator and denominator else None
        stages[stage] = dict(current=current, required=needed, additional_sessions_at_observed_rate=estimate)
    add("eligibility", eligible, gates["min_eligible_days"], eligible, completed)
    add("baseline", have, required, have, completed or verified)
    paired = _count(shadow.get("paired_trades"))
    days = len(shadow.get("days", []))
    add("prospective", paired, q["shadow"], paired, days)
    def tier_dates(arm, tier):
        return {r["day"] for r in shadow.get(arm, {}).get("logger_evidence", {}).get("rows", [])
                if r["main"] == (tier == "main")}
    if ranking in ("main", "fallback"):
        hits = len(tier_dates("baseline", ranking) & tier_dates("candidate", ranking))
        add("ranking_pairs", hits, SHADOW_PAIRS, hits, days)
    coverage = {}
    for tier in ("main", "fallback"):
        for side in ("long", "short"):
            count = counts[tier, side]
            coverage[tier + "_" + side] = dict(observed=count, per_session=count/n if n else None,
                                               sessions_per_five=ceil(5*n/count) if count else None)
    # A shadow block can add only one new period, even if it runs for sixty days.
    waiting = []
    for name in ("prospective", "ranking_pairs"):
        if name in stages:
            row = stages[name]
            if row["current"] + max(0, gates["max_shadow_days"] - days) < row["required"]:
                waiting.append(name)
    directional = {}
    remaining = max(0, gates["max_shadow_days"] - days)
    if state.get("holdout") and isinstance(state.get("walk_forward"), list):
        for arm in ("baseline", "candidate"):
            periods = [part.get(arm, {}).get("logger_evidence", {}).get("rows", [])
                       for part in [*state["walk_forward"], state["holdout"], shadow]]
            deficits = Counter()
            for tier in ("main", "fallback"):
                for side in ("long", "short"):
                    dates = [{r["day"] for r in period if r["main"] == (tier == "main") and r["direction"] == side}
                             for period in periods]
                    key = f"{arm}_{tier}_{side}"
                    samples = len(set().union(*dates))
                    prior = sum(bool(group) for group in dates[:-1])
                    deficit = max(0, 5-samples, int(prior == 1 and not dates[-1]))
                    deficits[tier] += deficit
                    if prior == 0:
                        waiting.append(key+"_prior_period")
                    directional[key] = dict(samples=samples, periods=prior+int(bool(dates[-1])),
                        shadow_samples=len(dates[-1]), additional_minimum=deficit,
                        additional_at_observed_rate=(0 if not deficit else
                            ceil(deficit*days/len(dates[-1])) if dates[-1] and days else None))
            deficits["main"] = max(deficits["main"], MIN_MAIN_TRADES-len(tier_dates(arm,"main")))
            if ranking in ("main", "fallback"):
                deficits[ranking] = max(deficits[ranking], SHADOW_PAIRS-hits)
            if sum(deficits.values()) > remaining:
                waiting.append(arm+"_directional_volume")
    def estimate(*names):
        values = [stages[k]["additional_sessions_at_observed_rate"] for k in names if k in stages]
        return max(values) if None not in values else None
    baseline_wait = 0 if issued else estimate("eligibility","baseline")
    prospective_wait = estimate("prospective","ranking_pairs")
    projected = (baseline_wait + prospective_wait if baseline_wait is not None
                 and prospective_wait is not None and not waiting else None)
    stages["main_per_period"] = {"required": MIN_MAIN_TRADES, "periods": FOLDS + 2}
    from .selection_audit import transitions
    return dict(promotion_eligible=False, stage=state.get("status", "unknown"), counts=stages,
                **({"tier_transitions": transitions(state)} if state.get("tier") == "recorded" else {}),
                baseline_window_selected=issued, replay_mix=coverage, impossible_in_remaining_shadow=waiting,
                paired_volume_wait_sessions=projected, direction_requirements=directional,
                minimum_paper_probation_trades=q["shadow"],
                shadow_days_used=days, shadow_limit=gates["max_shadow_days"],
                further_checks=["direction and logger coverage", "unused holdout", "paired significance",
                                "market weeks", "stress", "prospective shadow", "flat account", "paper probation"],
                limit="Volume estimates only. The paired wait excludes directional mix, data gaps, outcome gates and probation.")


def detection(root, state):
    """Quote the reserved test or the next unspent attempt. Never reserve in a report."""
    from .locked_validation import _load
    from .research import TERMINAL_STAGES
    versions = {}
    try:
        for i, path in enumerate(sorted((root / "ranking-trials").glob("*.json")), 1):
            receipt = _load(path)
            if (path.name != f"{i:07d}.json" or receipt["attempt"] != i or not receipt["version"]
                    or receipt["version"] in versions):
                raise ValueError("invalid ranking receipt")
            versions[receipt["version"]] = i
        active = state.get("ranking_attempt") if state.get("stage") not in TERMINAL_STAGES else None
        if active is not None and versions.get(state["candidate"]["version"]) != active:
            raise ValueError("missing ranking receipt")
        return dict(power(active or len(versions)+1), reserved=bool(active), status="estimated")
    except (TypeError, ValueError, KeyError, OSError, AttributeError):
        return dict(status="unverified_trials", promotion_eligible=False)


@lru_cache(maxsize=8)
def power(attempt=1):
    """Fixed simulation of *necessary* sign tests, not a forecast of actual approvals."""
    from .ranking_evidence import FAMILY, threshold
    alpha = threshold(attempt)
    from .refinement_audit import HORIZON
    trials = 4096
    rng = Random(849103)
    result = []
    for n in (10, 20, 40):
        # The first rollback look spends alpha across both trial and version sequences.
        tails = [sum(comb(n, j) for j in range(i, n+1)) / 2**n for i in range(n+1)]
        for p in (.5, .65, .8, .95):
            promote = revert = 0
            for _ in range(trials):
                wins = sum(rng.random() < p for _ in range(n))
                promote += tails[wins] * FAMILY <= alpha
                revert += tails[wins] * FAMILY * 4 <= .05
            result.append(dict(discordant=n, favorable_probability=p,
                               promotion_sign_pass=promote/trials, first_rollback_sign_pass=revert/trials))
    return dict(simulations_per_case=trials, horizon=HORIZON, family=FAMILY, scenarios=result,
                attempt=attempt, threshold=alpha, minimum_unopposed_gains=ceil(log2(FAMILY/alpha)),
                promotion_eligible=False, limit="Conditional sign-test sensitivity only. The 50% row models no edge. "
                "Real promotions and rollbacks require every other gate, too.")


def readiness(days, base=None, *, blockers=()):
    """Explain observed eligibility separately from continuous baseline integrity."""
    from .recorded_history import window_fingerprint
    result = dict(promotion_eligible=False, status="not_replayed" if base is None else
                  "blocked" if blockers else "checked", days={}, blockers=list(blockers),
                  fingerprint=window_fingerprint({d["day"]:d["fingerprint"] for d in days}))
    checks = (base or {}).get("replay_checks", {})
    for item in days:
        day = item["day"]
        raw = checks.get(day)
        reasons = []
        if not item.get("band_entry_steps"):
            reasons.append("no_in_band_entry_quote")
        if not item.get("seeded_start"):
            reasons.append("no_start_seed")
        if not item.get("band_decisions"):
            reasons.append("no_band_decisions")
        if raw is not None:
            reasons.extend(k for k in ("review_seed_gaps", "missing_signals", "entry_quote_gaps",
                                        "exit_quote_gaps", "borrow_gaps","errors","gaps","missing") if raw.get(k))
            if raw["matched"] != raw["checked"] or raw["checked"] < raw["entries"]:
                reasons.append("decision_reproduction")
        result["days"][day] = dict(entry_quote=bool(item.get("band_entry_steps")), issues=reasons, checks=raw,
                                   trades=(base or {}).get("by_day", {}).get(day, {}).get("trades"))
    result["entry_quote_days"] = sum(d["entry_quote"] for d in result["days"].values())
    result["checked_days"] = len(set(checks).intersection(result["days"]))
    if base is not None and result["checked_days"] != len(days) and not blockers:
        result["status"] = "incomplete_checks"
    return result


def _stamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        raise ValueError("ambiguous observation")
    return stamp.astimezone(EASTERN)


_TERMINAL = {"filled", "canceled", "rejected"}
_IDENTITY = ("symbol", "side", "fallback", "quantity")
_TRANSITIONS = {
    "intent": {"accepted", "recovered", "rejected", "uncertain", "throttled", "expired"},
    "uncertain": {"uncertain", "recovered", "rejected"},
    "accepted": _TERMINAL | {"partial"},
    "recovered": _TERMINAL | {"partial"},
    "partial": {"partial", "filled", "canceled"},
}


def _observed(path, days):
    """Join every entry order in the bounded tail, retaining only its cumulative fill."""
    entries, keys, gaps = {}, {}, set()
    if path.is_symlink() or not path.is_file():
        return entries, gaps
    size = path.stat().st_size
    with path.open("rb") as tape:
        truncated = size > 8 * 1024**2
        if truncated:
            tape.seek(size - 8 * 1024**2)
            tape.readline(65536)
        for raw in tape:
            r = json.loads(raw)
            if r.get("role") != "ENTRY":
                continue
            at = _stamp(r["at"])
            day = at.date().isoformat()
            if truncated:
                gaps.add(day)
                truncated = False
            if day not in days:
                continue
            key, event = r["client_order_id"], r["event"]
            if (not isinstance(key, str) or not key or type(r["quantity"]) is not int or r["quantity"] < 1
                    or type(r["fallback"]) is not bool or r["side"] not in ("BUY", "SHORT") or not r["symbol"]):
                gaps.add(day)
                continue
            filled = r.get("filled_quantity", 0)
            if (type(filled) is not int or not 0 <= filled <= r["quantity"]
                    or (event == "filled") != (filled == r["quantity"])
                    or (event == "partial" and not filled)
                    or (filled and event not in {"partial", "canceled", "filled"})):
                gaps.add(day)
                continue
            if event == "intent" and key not in keys:
                if entries.get(day):
                    previous = entries[day][-1]
                    if previous["event"] not in _TERMINAL or at < keys[previous["client_order_id"]][1]:
                        gaps.add(day)  # An additional entry cannot precede the previous order's receipt.
                current = {k: r[k] for k in (*_IDENTITY, "at", "event", "client_order_id")}
                entries.setdefault(day, []).append(current)
                keys[key] = day, at, current
                continue
            if key not in keys:
                gaps.add(day)  # Unpaired receipt, including a missing follow-up intent.
                continue
            origin, last, current = keys[key]
            if (origin != day or at < last or any(r[k] != current[k] for k in _IDENTITY)
                    or event not in _TRANSITIONS.get(current["event"], ())
                    or filled < current.get("filled_quantity", 0)):
                gaps.update((origin, day))
                continue
            if event == "expired":
                # The final book went stale before transmission.
                entries[day].remove(current)
            if filled:
                price = float(r["fill_price"])
                if not isfinite(price) or price <= 0:
                    raise ValueError("invalid journal price")
                current.setdefault("first_fill", r["at"])
                current.setdefault("partial", filled < current["quantity"])
                current.update(filled_quantity=filled, fill_price=price)
            current.update(event=event)
            keys[key] = day, at, current
    return entries, gaps


def _metrics(p, a):
    for row in (p, a):
        if not 0 <= row.get("filled_quantity", 0) <= row["quantity"] or row["quantity"] <= 0:
            raise ValueError("unusable fill")
    def ratio(row):
        return row.get("filled_quantity", 0) / row["quantity"]
    out = dict(actual_fill_fraction=ratio(a), replay_fill_fraction=ratio(p),
               actual_rejection=int(a["event"] == "rejected"), replay_rejection=int(p["event"] == "rejected"),
               actual_partial=int(a.get("partial", False)), replay_partial=int(p.get("partial", False)),
               fill_fraction_error=ratio(a)-ratio(p),
               partial_error=int(a.get("partial", False))-int(p.get("partial", False)),
               rejection_error=int(a["event"] == "rejected")-int(p["event"] == "rejected"))
    if ratio(p) and ratio(a):
        def delay(row):
            return (_stamp(row["first_fill"]) - _stamp(row["at"])).total_seconds()
        if min(delay(p), delay(a)) < 0:
            raise ValueError("negative delay")
        out["observed_delay_error_s"] = delay(a) - delay(p)
        prices = [float(row["fill_price"]) for row in (p, a)]
        if not all(isfinite(v) and v > 0 for v in prices):
            raise ValueError("invalid price")
        out["adverse_price_bps"] = (prices[1]/prices[0]-1)*10000 * (1 if a["side"] == "BUY" else -1)
    return out


def _same_decision(a, p):
    return (all(a[k] == p[k] for k in _IDENTITY)
            and abs((_stamp(a["at"])-_stamp(p["at"])).total_seconds()) <= 30)


def _sizes(rows):
    """Report shares, not a utilization percentage inferred from simulated capital."""
    if not rows:
        return None
    fills = [r.get("filled_quantity", 0) for r in rows]
    value = fsum(q * float(r["fill_price"]) for q, r in zip(fills, rows) if q)
    if not isfinite(value):
        raise ValueError("invalid entry notional")
    return dict(attempts=len(rows), first_requested_shares=rows[0]["quantity"],
                rejected_order_quantities=[r["quantity"] for r in rows if r["event"] == "rejected"],
                first_filled_shares=fills[0], later_filled_shares=sum(fills[1:]),
                filled_shares=sum(fills), filled_notional_usd=round(value, 4),
                terminal=all(r["event"] in _TERMINAL for r in rows))


def _allocation_fit(actual, campaign):
    """No pairing of a whole sequence based on the first order alone."""
    predicted = campaign.get("attempts", [])
    audit = campaign.get("audit", {})
    paper = _sizes(actual)
    replay = None if campaign.get("truncated") else _sizes(predicted)
    if replay:
        replay.update({k: campaign[k] for k in ("modeled_budget_fraction", "stop_reason", "requests_above_displayed")
                       if k in campaign})
    if not paper or not replay or not paper["terminal"] or not replay["terminal"]:
        reason = "unobserved_or_incomplete"
    elif len(actual) != len(predicted):
        reason = "different_attempt_count"
    elif any(not _same_decision(a, p) for a, p in zip(actual, predicted)):
        reason = "different_decision_or_size"
    elif any((a["event"] == "rejected") != (p["event"] == "rejected") for a, p in zip(actual, predicted)):
        reason = "different_rejection_sequence"
    elif not any(p.get("residual") for p in predicted):
        reason = "no_followup"
    elif campaign.get("recorded_submissions", {}).get("legacy_depth_capped"):
        # Equal terms on deep books cannot establish how the paper policy
        # handled a request larger than the opposing depth.
        reason = "legacy_sizing"
    elif (not audit.get("entries") or audit["checked"] != audit["matched"] or audit["quantity_differences"]
          or audit["gaps"] or audit["missing"]
          or audit["entries"] != sum(p.get("residual", False) and p["event"] != "rejected" for p in predicted)):
        reason = "unverified_followup"
    else:
        reason = "paired"
        previous = None
        for a, p in zip(actual, predicted):
            if p.get("residual") and (not previous or previous["event"] != "filled"
                                      or any(previous[k] != a[k] for k in ("symbol", "side", "fallback"))):
                reason = "unverified_followup"
                break
            if a["event"] != "rejected":
                previous = a
    return dict(paper=paper, replay=replay, comparison=reason,
                recorded_submissions=campaign.get("recorded_submissions", {}))


def execution_fit(path, predictions, days, *, allocations=None):
    """Match by date, decision time, tier, instrument, direction and exact first order size."""
    out = dict(promotion_eligible=False, scope="first entry, last 90 recorded sessions, observed paper fills",
               matched=0, groups={}, exclusions=Counter())
    days = sorted(set(days))[-90:]
    try:
        attempts, gaps = _observed(path, set(days))
        samples = defaultdict(lambda: defaultdict(list))
        if allocations is not None:
            out["allocations"] = dict(paired=0, exclusions=Counter(), by_day={}, promotion_eligible=False)
        for d in days:
            observed = attempts.get(d, []) if d not in gaps else []
            if allocations is not None and (d in attempts or d in allocations or d in gaps):
                fit = _allocation_fit(observed, allocations.get(d, {}))
                totals = out["allocations"]
                totals["by_day"][d] = fit
                if fit["comparison"] == "paired":
                    totals["paired"] += 1
                else:
                    totals["exclusions"][fit["comparison"]] += 1
            p, a = predictions.get(d), observed[0] if observed else None
            if not p or not a or a["event"] not in _TERMINAL or p["event"] not in _TERMINAL:
                out["exclusions"]["unobserved_or_incomplete"] += 1
                continue
            if not _same_decision(a, p):
                out["exclusions"]["different_decision_or_size"] += 1
                continue
            group = ("fallback_" if a["fallback"] else "main_") + ("long" if a["side"] == "BUY" else "short")
            for metric, value in _metrics(p, a).items():
                samples[group][metric].append(value)
            out["matched"] += 1
        for group, metrics in samples.items():
            out["groups"][group] = {k: dict(n=len(v), mean=fsum(v)/len(v), mean_absolute=fsum(map(abs,v))/len(v))
                                    for k,v in metrics.items()}
        out["status"] = "observed" if out["matched"] else "waiting_for_matched_orders"
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError):
        return dict(status="unverified_journal", matched=0, promotion_eligible=False)
    return out
