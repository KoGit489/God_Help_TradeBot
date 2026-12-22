"""Predeclared checks on challenger I. No parameter selection or broker access."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from math import ceil, log, log1p
import re

from . import adaptive_model as model
from .locked_validation import _load, _seal, digest
from .ranking_evidence import threshold


def version(root, tier, plan, method, *, publish=False):
    """Charge each new testing protocol once, even on restarts or plan changes.

    A run made before this ledger existed is identified by its immutable
    directory, including unsuccessful runs. Previous dates can warm a new
    estimator but cannot count toward its confirmatory test.
    """
    base = root / "adaptive"
    folder = base / "versions" / tier
    key = digest([plan, method, tier])[:20]
    chain = digest(["learning-protocol", tier])
    seen = set()
    records = []
    for i, p in enumerate(sorted(folder.glob("*.json")), 1):
        r = _load(p)
        if (p.name != f"{i:07d}.json" or r["attempt"] != i or r["previous"] != chain
                or r["tier"] != tier or r["key"] in seen or not re.fullmatch("[a-f0-9]{20}", r["key"])
                or r["after"] and date.fromisoformat(r["after"]).isoformat() != r["after"]):
            raise ValueError("broken research version chain")
        chain = digest(r)
        seen.add(r["key"])
        records.append(r)
    if key in seen and records[-1]["key"] != key:
        raise ValueError("retired research version")
    if key not in seen:
        if not publish:
            raise ValueError("unregistered research version")
        past = {}
        for directory in sorted(base.glob("*")):
            if directory.name == key or not re.fullmatch("[0-9a-f]{20}", directory.name):
                continue
            last = max(directory.glob("????-??-??.json"), default=None)
            if last and _load(last)["tier"] == tier:
                past[directory.name] = date.fromisoformat(last.stem).isoformat()
        if records and any(k not in seen for k in past):
            raise ValueError("unregistered prior evidence")
        cutoff = max([*past.values(), *(r["after"] for r in records)], default="")
        for k in [*sorted(set(past) - seen), key]:
            n = len(records)+1
            r = dict(tier=tier, key=k, attempt=n, previous=chain, after=cutoff if k == key else "")
            if _seal(folder / f"{n:07d}.json", r) != r:
                raise ValueError("research protocol changed")
            chain = digest(r)
            records.append(r)
    return dict(records[-1], threshold=len(model.SIDES)*len(model.TARGET)/threshold(len(records)), chain=chain)


def concentration(informative, held):
    """Count one day's weight even if several issuers share a positive label."""
    weights = [Counter(), Counter()]
    clusters = defaultdict(set)
    covered = tagged = 0
    for g in informative:
        day = g[0]["day"]
        week = date.fromisoformat(day).isocalendar()[:2]
        clusters["week", week].add(day)
        for is_hit, block in enumerate(weights):
            rows = [r for r in g if (r["outcome"] == "target") == bool(is_hit)]
            for r in rows:
                issuer = r.get("issuer_id") or "symbol/"+r["symbol"]
                covered += int(bool(r.get("issuer_id")))
                block[issuer] += 1/len(rows)
                clusters["issuer", issuer].add(day)
                if r.get("event_id"):
                    clusters["event", r["event_id"]].add(day)
                    tagged += 1
    counts = {k: sum(kind == k for kind, _ in clusters) for k in ("week","issuer","event")}
    gains = {h["day"]: h["target_gain"] for h in held}
    # Removing one cluster removes the entire paired date. Never selectively
    # keep the remaining, possibly easier, names on that same date.
    total = sum(gains.values())
    worst = {k: min((total-sum(gains[d] for d in sorted(ds)) for (kind, _), ds in clusters.items()
                     if kind == k), default=None) for k in counts}
    peak = max((max(b.values())/len(informative) for b in weights if b), default=0.)
    return dict(groups=counts, issuer_identified_rows=covered, event_tagged_rows=tagged,
                largest_issuer_share=peak, worst_remaining_target_gain=worst,
                passed=counts["week"] >= 2 and peak <= model.MAX_WEIGHT+1e-9
                and all(v is None or v > 1e-12 for v in worst.values()))


def difficulty(held, boundary, sessions):
    """Exact best-case crossing under uninterrupted perfect future contrasts."""
    logs = [sum(log1p(b*h["x"]) for h in held) for b in model.BETS]
    # Upper and lower bounds on the mixture differ by at most the arm count.
    lo, hi = -1, max(0, ceil((log(boundary*len(logs))-max(logs))/log1p(min(model.BETS))))
    from math import exp
    while hi-lo > 1:
        mid = (hi+lo)//2
        if sum(exp(min(600, x+mid*log1p(b))) for x, b in zip(logs, model.BETS)) >= boundary*len(logs):
            hi = mid
        else:
            lo = mid
    n = sum(h["tested"] and h["contrast"] for h in held)
    return dict(informative=n, neutral=len(held)-n, ideal_additional_contrasts=hi,
                minimum_additional_measured=max(0, model.WARMUP-sessions)+max(hi, model.HOLD-len(held)),
                at_observed_contrast_rate=ceil(hi*len(held)/n) if n >= 5 and len(held) >= 10 else None,
                assumes_perfect_future_contrasts=True)


def ablation(rows, auxiliary, tier, after):
    """Fixed same-day comparisons. Never choose the best-looking variant."""
    groups = model._groups(rows, tier)
    runs = {}
    for label, data in (("none", ()), ("own", [r for r in auxiliary if r["tier"] == tier]),
                        ("other", [r for r in auxiliary if r["tier"] != tier]), ("pooled", auxiliary)):
        prior = model._auxiliary(data, tier)
        runs[label] = {}
        for s in model.SIDES:
            trained, _, held, count = model._series(groups, tier, s, prior, after=after)
            cutoff = groups[s][-1][0]["day"] if groups[s] else ""
            active = [r for at, batches in prior.items() if at <= cutoff for g in batches for r in g]
            sources = Counter(f'{r["tier"]}/{r["side"]}/{r.get("source")}' for r in active)
            runs[label][s] = dict(as_of=cutoff or None, days=count, rows=len(active), sources=sources,
                                  held=held, terms=trained["terms"])
    result = {}
    for side in model.SIDES:
        base = runs["none"][side]
        result[side] = {}
        for label, run in runs.items():
            stats = run[side]
            held, terms = stats["held"], stats["terms"]
            paired = [(a,b) for a,b in zip(base["held"], held, strict=True)
                      if a["tested"] and b["tested"] and a["day"] == b["day"]]
            result[side][label] = dict(
                **{k:v for k,v in stats.items() if k not in ("held","terms")},
                active_terms=len(terms), changed_terms=sum(v != base["terms"].get(k) for k,v in terms.items()),
                paired_days=len(paired), target_gain=sum(b["target_gain"]-a["target_gain"] for a,b in paired),
                score_gain=sum(b["gain"]-a["gain"] for a,b in paired))
    return result


def joint(record, primary):
    """Only match the actual, complete simultaneous joint competition."""
    rows = [r for r in record["rows"] if r["group"] == "joint"]
    if len(rows) != 3 or len({r["side"] for r in rows}) != 2:
        return []
    by_key = {(r["time"],r["side"],r["symbol"]):r for r in primary}
    result = []
    for r in rows:
        p = by_key.get((r["time"],r["side"],r["symbol"]))
        if not p or any(p[k] != r[k] for k in ("outcome","net_return")):
            return []
        result.append(dict(p, rank=r["rank"], group="joint"))
    return result
