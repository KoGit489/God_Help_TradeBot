"""Predeclared directional challenger I. No prediction here can authorize a trade.

The held-forward test uses a single bounded concordance per market day. If its
conditional mean is nonpositive given past evidence, each product of (1 + b*x)
for fixed b in (0,1) is a nonnegative supermartingale under that null. Their
equal mixture is also one. Ville's inequality bounds the chance it ever reaches
80 by 1/80 per direction in one fixed run. Operational screening uses
the stricter four-stream boundary assigned by research_quality.version,
charging subsequent protocols and excluding previously tested dates.
The separate execution tests have their own budget. The null concerns relative target
ordering on measurable rosters. It says nothing about trading profitability.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from hashlib import sha256
from itertools import combinations
from math import exp, isfinite, log, log1p, sqrt

from . import signal_model as base
from .finalist_models import MAX_WEIGHT, MIN_SYMBOLS, SIDES, TARGET
from .historical_inputs import valid_symbol
from .market_context import FIELDS as MARKET_FIELDS
from .signal_features import FIELDS as SIGNAL_FIELDS, REGIMES

VERSION = "adaptive-directional-v1"
FIELDS = (*SIGNAL_FIELDS, *MARKET_FIELDS)
WARMUP, HOLD = 10, 10
MIN_DAYS = WARMUP + HOLD
BETS = (.2, .5, .8)
THRESHOLD = len(SIDES) * len(TARGET) / .05
NULLS = 8
PERTURBATION = .10
LIMIT = .35
BUDGET = .90
ERRORS = (KeyError, TypeError, ValueError, ArithmeticError, IndexError, AttributeError)


def _features(row):
    return (isinstance(row, dict) and row.get("regime") in REGIMES
            and all(row.get(k) is None or base._number(row[k], 0, 1) for k in FIELDS)
            and any(row.get(k) is not None for k in FIELDS))


def _date(day):
    return type(day) is str and date.fromisoformat(day).isoformat() == day


def _groups(rows, tier):
    """Only complete original directional groups. Never salvage one name for a test."""
    groups = {side: defaultdict(list) for side in SIDES}
    for r in rows:
        if not _date(r["day"]) or r.get("group", r["side"]) != r["side"] or r.get("tier", tier) != tier:
            raise ValueError("inconsistent directional observation")
        groups[r["side"]][r["day"]].append(r)

    def complete(day, group):
        ranks = [r.get("rank") for r in group]
        if any(x is not None for x in ranks) and (
                not all(type(x) is int for x in ranks) or sorted(ranks) != list(range(1, len(group)+1))):
            return False
        return (1 <= len(group) <= 3 and len({r["symbol"] for r in group}) == len(group)
                and all(_features(r) and valid_symbol(r["symbol"]) and r.get("available_day", day) == day
                        and r.get("source") != "historical_bars"
                        and r.get("outcome") in ("target", "stop", "neither")
                        and base._number(r.get("net_return"), -1e6, 1e6)
                        and not any(r.get(k) for k in ("synthetic", "inferred", "delayed", "post_entry", "auxiliary"))
                        for r in group))

    return {side: [sorted(group, key=lambda r: r["symbol"]) for day, group in sorted(days.items())
                   if complete(day, group)] for side, days in groups.items()}


def _auxiliary(rows, tier):
    # One independent availability date per observation. No duplicate sources
    # multiplying the influence of a name. Conflicting duplicate rows abstain.
    panel = {}
    for r in rows:
        day = r["day"]
        at = r.get("available_day", day)
        if (not _date(day) or not _date(at) or at < day or r.get("tier", tier) not in TARGET
                or r.get("promotion_eligible") is not False or not valid_symbol(r["symbol"])
                or r.get("side") not in SIDES or not _features(r)
                or r.get("outcome") not in ("target", "stop", "neither")
                or not base._number(r.get("net_return"), -1e6, 1e6)
                or any(r.get(k) for k in ("synthetic", "inferred", "delayed", "post_entry"))):
            continue
        key = at, day, r["symbol"], r["side"], r.get("tier", tier)
        if panel.setdefault(key, r) != r:
            panel[key] = None
    daily, sealed = defaultdict(lambda: defaultdict(list)), set()
    for key in sorted(panel):
        at, day = key[:2]
        if panel[key] is None or key[1:] in sealed:
            continue
        sealed.add(key[1:])
        daily[at][day].append(panel[key])
    return {at: list(groups.values()) for at, groups in daily.items()}


class _Moments:
    """Session-balanced sufficient statistics, with missing inputs left out."""

    def __init__(self):
        self.n = 0
        self.mass = self.x = self.xx = 0.
        self.target = self.close = self.xt = self.xc = 0.
        self.names = Counter()
        self.largest = 0.
        self.lows, self.highs = [], []
        self.extremes = {}

    def observe(self, values):
        if not values:
            return
        self.n += 1
        xs = [v[0] for v in values]
        self.lows = sorted([*self.lows, min(xs)])[:3]
        self.highs = sorted([*self.highs, max(xs)], reverse=True)[:3]
        for x, symbol, t, c, w in values:
            self.names[symbol] += w
            self.largest = max(self.largest, self.names[symbol])
            lo, hi = self.extremes.get(symbol, (x, x))
            self.extremes[symbol] = min(lo, x), max(hi, x)
            self.mass += w
            self.x += w * x
            self.xx += w * x * x
            self.target += w * t
            self.close += w * c
            self.xt += w * x * t
            self.xc += w * x * c

    def slope(self):
        if self.n < WARMUP or len(self.names) < MIN_SYMBOLS or self.largest > self.mass * MAX_WEIGHT + 1e-9:
            return None
        center = self.x / self.mass
        if self.lows[2] >= center-1e-6 or self.highs[2] <= center+1e-6:
            return None
        below = above = 0
        for lo, hi in self.extremes.values():
            below += lo < center-1e-6
            above += hi > center+1e-6
            if min(above, below) >= 3:
                # Fixed ridge penalty for bounded inputs. Missing terms produce
                # exactly zero effect at use time by centering on observed data.
                scale = self.xx - center*self.x + 3.
                return (self.xt-center*self.target)/scale, (self.xc-center*self.close)/scale
        return None


class _History:
    def __init__(self, *, primary=False):
        self.columns = {k: _Moments() for k in FIELDS}
        self.pairs = defaultdict(lambda: [0.] * 6) if primary else None
        self.days = 0
        self.target, self.close = 1., 0.

    def update(self, group, tier):
        self.days += 1
        columns = defaultdict(list)
        names = Counter(r["symbol"] for r in group)
        for r in group:
            # One session of mass, then one equal share per security even
            # when both directions and both strategies observed that name.
            w = 1 / (len(names) * names[r["symbol"]])
            t, c = base._labels(r, r.get("tier", tier))
            self.target += w * t
            self.close += w * c
            known = [k for k in FIELDS if r.get(k) is not None]
            for k in known:
                columns[k].append((r[k], r["symbol"], t, c, w))
            if self.pairs is not None:
                for a, b in combinations(known, 2):
                    x, y = r[a], r[b]
                    p = self.pairs[a, b]
                    p[0] += w
                    p[1] += w*x
                    p[2] += w*y
                    p[3] += w*x*x
                    p[4] += w*y*y
                    p[5] += w*x*y
        for k, values in columns.items():
            self.columns[k].observe(values)

    def redundancy(self, active):
        pairs = []
        for (a, b), (n, sx, sy, xx, yy, xy) in self.pairs.items():
            if n + 1e-9 < WARMUP or a not in active or b not in active:
                continue
            var = (n*xx-sx*sx)*(n*yy-sy*sy)
            if var > 1e-10:
                rho = max(-1., min(1., (n*xy-sx*sy)/sqrt(var)))
                if abs(rho) >= .90:
                    pairs.append(dict(left=a, right=b, correlation=round(rho, 6)))
        return pairs


def _shrink(local, peer):
    # Transfer at most one fifth of a slope and never transfer its sign,
    # create a signal, or use another group to pass a local support test.
    if local * peer <= 0:
        return local
    return local + .20 * max(-abs(local), min(abs(local), peer - local))


def _train(own, other, prior):
    slopes = {k: value for k, col in own.columns.items() if (value := col.slope()) is not None}
    related = own.redundancy(slopes)
    repeats = Counter(k for pair in related for k in (pair["left"], pair["right"]))
    terms = {}
    for k, local in slopes.items():
        col = own.columns[k]
        peers = [p for h in (other, prior) if (p := h.columns[k].slope()) is not None]
        # Only direct local measurements control confidence. The two prior
        # sources together cannot contribute more than a single 20% blend.
        confidence = col.mass / (col.mass + 20)
        weights = []
        for j, raw in enumerate(local):
            if peers:
                raw = _shrink(raw, sum(p[j] for p in peers)/len(peers))
            weights.append(max(-LIMIT, min(LIMIT, raw * confidence / (1 + repeats[k]))))
        if any(weights):
            terms[k] = [col.x/col.mass, confidence, *weights]
    for j in (2, 3):
        scale = BUDGET / max(BUDGET, sum(abs(t[j]) for t in terms.values()))
        for t in terms.values():
            t[j] *= scale
    return (dict(target=round(own.target/(3+own.days), 9), close=round(own.close/(3+own.days), 9),
                 terms={k: [round(x, 9) for x in t] for k, t in terms.items()
                        if any(round(x, 9) for x in t[2:])}), related)


def _predict(model, row):
    t, c = model["target"], model["close"]
    baseline = base._blend(t, c)
    contributions = dict.fromkeys(FIELDS, 0.)
    coverage = 0
    for k in FIELDS:
        if k in model["terms"] and row.get(k) is not None:
            mean, _, target, close = model["terms"][k]
            coverage += 1
            x = row[k] - mean
            t += x * target
            c += x * close
            contributions[k] = x * base._blend(target, close)
    if coverage:
        return dict(score=baseline+sum(contributions.values()), baseline=baseline, contributions=contributions,
                    regime=row["regime"], target_index=t, close_index=c, observed_terms=coverage)


def _concordance(scores, labels, radii=None):
    # All informative comparisons within a day together earn at most one vote.
    # No target contrast (including singleton slates) gives a neutral factor.
    values = []
    for i, j in combinations(range(len(scores)), 2):
        if labels[i] == labels[j]:
            continue
        margin = (scores[i]-scores[j]) * (labels[i]-labels[j])
        if radii is not None:
            margin -= radii[i, j]
        values.append(int(margin > 1e-12) - int(margin < -1e-12))
    return sum(values)/len(values) if values else 0.


def _test(xs, threshold=THRESHOLD):
    # Log-space accumulation keeps the process valid for long archives.
    logs = [sum(log1p(b*x) for x in xs) for b in BETS]
    top = max(logs)
    log_e = top + log(sum(exp(v-top) for v in logs)/len(logs))
    return dict(log_e=log_e, e_value=exp(min(600, log_e)), threshold=threshold, passed=log_e >= log(threshold))


def _held(model, group, tier):
    day = group[0]["day"]
    events = [base._labels(r, tier) for r in group]
    labels = [x[0] for x in events]
    result = dict(day=day, tested=False, contrast=min(labels) < max(labels), x=0., robust=0., null=[0.]*NULLS,
                  target_gain=0., gain=0., regimes={}, omission={})
    estimates = [_predict(model, row) for row in group]
    if not all(estimates):
        return result
    scores = [v["score"] for v in estimates]
    radii = {(i, j): PERTURBATION * sum(abs(estimates[i]["contributions"][k]-estimates[j]["contributions"][k])
                                        for k in model["terms"])
             for i, j in combinations(range(len(group)), 2)}
    result.update(tested=True, x=_concordance(scores, labels), robust=_concordance(scores, labels, radii))
    # Deterministic null controls. Shuffle labels within a market date only.
    # All permutations are chosen without reading either outcomes or returns.
    for n in range(NULLS):
        offset = sha256(f"{day}/{n}".encode()).digest()[0] % len(group)
        result["null"][n] = _concordance(scores, labels[offset:]+labels[:offset])
    for row, (t, c), estimate in zip(group, events, estimates):
        error = estimate["score"] - base._blend(t, c)
        gain = (estimate["baseline"] - base._blend(t, c))**2 - error**2
        result["target_gain"] += ((t-model["target"])**2 - (t-estimate["target_index"])**2)/len(group)
        result["gain"] += gain/len(group)
        regime = row["regime"]
        result["regimes"][regime] = result["regimes"].get(regime, 0.) + gain/len(group)
        for k in model["terms"]:
            if row.get(k) is not None:
                v = estimate["contributions"][k]
                impact = ((error-v)**2 - error**2)/len(group)
                result["omission"][k] = result["omission"].get(k, 0.) + impact
    return result


def _effective(xs):
    """Lag-one positive dependence discount for diagnostics, never an extra vote."""
    if len(xs) < 2:
        return float(len(xs))
    mean = sum(xs) / len(xs)
    den = sum((x-mean)**2 for x in xs)
    rho = sum((x-mean)*(y-mean) for x, y in zip(xs, xs[1:])) / den if den else 0.
    return len(xs) / (1 + 2 * max(0., rho))


def _series(groups, tier, side, prior, *, after=""):
    # Both sides on day d are scored before either is available as a prior.
    own, other, auxiliary = _History(primary=True), _History(), _History()
    held = []
    dated = defaultdict(list)
    opposite = "long" if side == "short" else "short"
    by_day = {g[0]["day"]: g for g in groups[side]}
    peers = {g[0]["day"]: g for g in groups[opposite]}
    last = max(by_day, default="")
    for day in sorted(by_day.keys() | peers.keys() | prior.keys()):
        if day > last:
            break
        if day in by_day:
            if own.days >= WARMUP and day > after:
                model, _ = _train(own, other, auxiliary)
                held.append(_held(model, by_day[day], tier))
            own.update(by_day[day], tier)
        if day in peers:
            other.update(peers[day], tier)
        if day in prior:
            # One vote per original session, even when several years of
            # already observed history were imported on the same day.
            rebuild = any(g[0]["day"] in dated for g in prior[day])
            for group in prior[day]:
                dated[group[0]["day"]].extend(group)
            # New names from a previous date replace that date's mass for
            # future predictions only. Never add a second daily vote.
            if rebuild:
                auxiliary = _History()
            for group in dated.values() if rebuild else prior[day]:
                auxiliary.update(group, tier)
    model, pairs = _train(own, other, auxiliary)
    return model, pairs, held, auxiliary.days


def _diagnose(groups, held):
    results = {}
    for key in FIELDS:
        def omission(period):
            values = [item["omission"][key] for item in period if key in item["omission"]]
            return sum(values)/len(values) if values else None

        past, latest = omission(held[-2*HOLD:-HOLD]), omission(held[-HOLD:])
        results[key] = dict(
            held_days=sum(key in item["omission"] for item in held),
            prior=past, recent=latest, omission_gain=omission(held),
            decay=past > 0 >= latest if past is not None and latest is not None and len(held) >= 2*HOLD else None,
            by_regime={regime: omission([x for x in held if set(x["regimes"]) == {regime}]) for regime in REGIMES})
    conflicts = {}
    for key in ("matched_volume", "strength", "retention"):
        seen = []
        for group in groups:
            names = [r for r in group if (r.get("persistence") or 0.) >= .65
                     and r.get(key) is not None and r[key] <= .35]
            if names:
                seen.append(sum(r["outcome"] == "target" for r in names)/len(names))
        conflicts["high_persistence_low_" + key] = dict(
            days=len(seen), target_rate=sum(seen)/len(seen) if seen else None)
    return results, conflicts


def _assess(groups, tier, side, prior, details, after="", threshold=THRESHOLD):
    from .research_quality import concentration, difficulty
    model, pairs, held, auxiliary_days = _series(groups, tier, side, prior, after=after)
    sessions = groups[side]
    tested = [g for g in sessions[WARMUP:] if g[0]["day"] > after]
    names, diverse = base._support(sessions, MIN_DAYS)
    contrasts = [h for h in held if h["contrast"] and h["tested"]]
    test = _test([h["x"] for h in held], threshold)
    control = max(_test([h["null"][k] for h in held])["e_value"] for k in range(NULLS))
    regimes = {}
    for regime in REGIMES:
        values = [h["regimes"][regime] for h in held if regime in h["regimes"]]
        regimes[regime] = dict(days=len(values), gain=sum(values)/len(values) if values else None)
    supported = [v for k, v in regimes.items() if k != "unknown" and v["days"] >= 3]
    latest = held[-HOLD:]
    effective = _effective([h["x"] for h in contrasts])
    robust = sum(h["robust"] for h in held)
    # Decisions use all dates, including negative gains in homogeneous target
    # groups and periods where a model could not yet produce a valid score.
    reasons = []
    if len(sessions) < MIN_DAYS or len(held) < HOLD:
        reasons.append("minimum_dates")
    if not diverse or not base._support(tested, HOLD)[1]:
        reasons.append("ticker_diversity")
    informative = [g for g, h in zip(tested, held, strict=True) if h["contrast"] and h["tested"]]
    clusters = concentration(informative, held)
    if not clusters["passed"]:
        reasons.append("cluster_concentration")
    hits = base._subset(informative, lambda r: r["outcome"] == "target")
    misses = base._subset(informative, lambda r: r["outcome"] != "target")
    if not base._support(hits, MIN_SYMBOLS)[1] or not base._support(misses, MIN_SYMBOLS)[1]:
        reasons.append("target_contrast")
    if not model["terms"] or any(not h["tested"] for h in latest) or sum(h["tested"] for h in held) < .90*len(held):
        reasons.append("prediction_coverage")
    if not latest or not any(h["contrast"] for h in latest):
        reasons.append("no_recent_target_contrast")
    if not test["passed"]:
        reasons.append("sequential_evidence")
    if effective < 5:
        reasons.append("dependent_contrasts")
    if control >= THRESHOLD:
        reasons.append("negative_control")
    if len(held) + WARMUP < base.MIN_DAYS + 2*base.BLOCK and len(supported) < 2:
        reasons.append("early_regime_coverage")
    if any(v["gain"] < 0 for v in supported):
        reasons.append("regime_regression")
    if robust <= 0 or sum(h["robust"] for h in latest) <= 0:
        reasons.append("sensitivity")
    if any(sum(h[k] for h in period) <= 0 for period in (held, latest) for k in ("target_gain", "gain")):
        reasons.append("forecast_regression")
    model.update(days=len(sessions), symbols=names)
    report = dict(days=len(sessions), symbols=names, passed=not reasons, reasons=reasons,
                  auxiliary_days=auxiliary_days, held_days=len(held), contrast_days=len(contrasts),
                  excluded_old_tests=len(sessions[WARMUP:])-len(held), concentration=clusters,
                  unscored_days=sum(not h["tested"] for h in held), effective_contrasts=effective,
                  regimes=regimes, sequential=test, strongest_null=control,
                  perturbation=PERTURBATION, worst_case_concordance=robust / len(held) if held else None)
    if details:
        signals, conflicts = _diagnose(sessions, held)
        report.update(signals=signals, contradictions=conflicts, redundancy=pairs,
                      difficulty=difficulty(held, threshold, len(sessions)),
                      held_target_gain=sum(h["target_gain"] for h in held),
                      held_gain=sum(h["gain"] for h in held))
    return model, report


def diagnostics(rows, tier, *, auxiliary=(), after="", threshold=THRESHOLD):
    """Support and monitoring only. Neither repeated looks nor extra rows add dates."""
    if tier not in TARGET:
        raise ValueError("unknown strategy")
    groups, prior = _groups(rows, tier), _auxiliary(auxiliary, tier)
    return dict(version=VERSION, tier=tier, promotion_eligible=False, minimum_days=MIN_DAYS,
                test_family=len(SIDES)*len(TARGET), null_controls=NULLS,
                sides={s: _assess(groups, tier, s, prior, True, after, threshold)[1] for s in SIDES})


def fit(rows, tier, *, auxiliary=(), after="", threshold=THRESHOLD):
    """Return a candidate for external evaluation only. Never promote it here."""
    try:
        if tier not in TARGET:
            return None
        groups, prior = _groups(rows, tier), _auxiliary(auxiliary, tier)
        sides = {}
        for side in SIDES:
            sides[side], result = _assess(groups, tier, side, prior, False, after, threshold)
            if not result["passed"]:
                return None
        table = dict(version=VERSION, tier=tier, fields=list(FIELDS), sides=sides)
        return table if valid(table, tier) else None
    except ERRORS:
        return None


def valid(table, tier):
    """Bounded schema and weight budget for the order path."""
    try:
        if (tier not in TARGET or not isinstance(table, dict)
                or set(table) != {"version", "tier", "fields", "sides"} or table["version"] != VERSION
                or table["tier"] != tier or table["fields"] != list(FIELDS)
                or not isinstance(table["sides"], dict) or set(table["sides"]) != set(SIDES)):
            return False
        for model in table["sides"].values():
            if (not isinstance(model, dict) or set(model) != {"days", "symbols", "target", "close", "terms"}
                    or not base._counts(model, MIN_DAYS)
                    or not base._number(model["target"], 0., 1.) or not base._number(model["close"], 0., 1.)
                    or model["target"]+model["close"] > 1. + 1e-9):
                return False
            terms = model["terms"]
            if not isinstance(terms, dict) or not terms or not set(terms) <= set(FIELDS):
                return False
            for t in terms.values():
                if (not isinstance(t, list) or len(t) != 4 or not base._number(t[0], 0., 1.)
                        or not base._number(t[1], 1e-9, model["days"]/(model["days"]+20)+1e-9)
                        or any(not base._number(x, -LIMIT, LIMIT) for x in t[2:]) or not any(t[2:])):
                    return False
            if any(sum(abs(t[j]) for t in terms.values()) > BUDGET+1e-8 for j in (2, 3)):
                return False
        return True
    except ERRORS:
        return False


def explain(table, side, fields):
    if (not isinstance(table, dict) or not valid(table, table.get("tier"))
            or side not in SIDES or not _features(fields)):
        return None
    return _predict(table["sides"][side], fields)


def choose(table, rows):
    if (not isinstance(table, dict) or not valid(table, table.get("tier"))
            or not isinstance(rows, (list, tuple)) or len(rows) != 3):
        return None
    decisions = []
    for item in rows:
        if (not isinstance(item, (list, tuple)) or len(item) != 2 or item[0] not in SIDES
                or not _features(item[1])):
            return None
        estimate = _predict(table["sides"][item[0]], item[1])
        if estimate is None:
            return None
        decisions.append(estimate["score"])
    return max(range(3), key=decisions.__getitem__)
