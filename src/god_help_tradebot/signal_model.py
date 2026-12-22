"""Fixed, directional signal challenger. Its training checks cannot approve a promotion.

Each complete directional session has one vote. We use only the declared
nomination-time fields. The two regression outputs are bounded ranking indices,
not probabilities. Missing values make zero contribution after centering.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from math import isfinite

from .finalist_models import MAX_WEIGHT, MIN_DAYS, MIN_SYMBOLS, SIDES, TARGET
from .historical_inputs import valid_symbol
from .signal_features import FIELDS, REGIMES

VERSION = "directional-ridge-v1"
BLOCK = 10
CHECKS = 4
TARGET_WEIGHT = .90
INTERACTIONS = dict(failed_breakout=.5, rejection_proxy=.5, exhaustion=.25,
                    weak_survival_extension=.25, volume_strength=.25)
ERRORS = (KeyError, TypeError, ValueError, OverflowError, IndexError, AttributeError)


def _number(x, low, high):
    return type(x) in (int, float) and low <= x <= high and isfinite(x)


def _features(row):
    return (isinstance(row, dict) and row.get("regime") in REGIMES
            and all(row.get(k) is None or _number(row[k], 0, 1) for k in FIELDS)
            and any(row.get(k) is not None for k in FIELDS))


def _groups(rows):
    by_side = {side: defaultdict(list) for side in SIDES}
    for row in rows:
        if (date.fromisoformat(row["day"]).isoformat() != row["day"]
                or row.get("group", row["side"]) != row["side"]):
            raise ValueError("not a directional session")
        by_side[row["side"]][row["day"]].append(row)

    def complete(group):
        return (1 <= len(group) <= 3 and len({r["symbol"] for r in group}) == len(group)
                and all(valid_symbol(r["symbol"]) and _features(r)
                        and r.get("outcome") in ("target", "stop", "neither")
                        and _number(r.get("net_return"), -1e6, 1e6) for r in group))

    return {side: [sorted(group, key=lambda r: r["symbol"]) for _, group in sorted(days.items())
                   if complete(group)] for side, days in by_side.items()}


def _votes(groups):
    for group in groups:
        for row in group:
            yield row, 1 / len(group)


def _subset(groups, keep):
    return [part for group in groups if (part := [r for r in group if keep(r)])]


def _support(groups, minimum=MIN_DAYS):
    weights = Counter()
    for r, w in _votes(groups):
        weights[r["symbol"]] += w
    diverse = (len(groups) >= minimum and len(weights) >= MIN_SYMBOLS
               and max(weights.values()) <= MAX_WEIGHT * len(groups) + 1e-9)
    return len(weights), diverse


def _repeats(groups):
    """A lone outlier, or one ticker repeating across dates, cannot set a slope."""
    if len(groups) < 3:
        return False
    weights = Counter()
    for r, w in _votes(groups):
        weights[r["symbol"]] += w
    return len(weights) >= 3 and max(weights.values()) <= .5 * len(groups) + 1e-9


def _center_if_supported(groups, name):
    known = _subset(groups, lambda r: r.get(name) is not None)
    if not _support(known)[1]:
        return None
    # Dropping missing values can concentrate a feature on one name even
    # if the whole roster is diverse. Preserve the original session weights.
    weights = Counter()
    total = 0.
    for row, weight in _votes(groups):
        if row.get(name) is not None:
            weights[row["symbol"]] += weight
            total += row[name] * weight
    mass = sum(weights.values())
    if max(weights.values()) > MAX_WEIGHT * mass + 1e-9:
        return None
    mean = round(total / mass, 9)
    if (_repeats(_subset(known, lambda r: r[name] < mean - 1e-6))
            and _repeats(_subset(known, lambda r: r[name] > mean + 1e-6))):
        return mean
    return None


def _labels(row, tier):
    # Positive non-target close AND fraction retained. Stops and targets get
    # no secondary credit. This head estimates joint, not conditional, utility.
    close = 0.
    if row["outcome"] == "neither" and row["net_return"] > 0:
        close = .5 + .5 * min(1., row["net_return"] / TARGET[tier])
    return float(row["outcome"] == "target"), close


def _blend(target, close):
    return TARGET_WEIGHT * target + (1 - TARGET_WEIGHT) * close


def _solve(matrix):
    """Eliminate two right-hand sides together. Positive ridge makes every pivot positive."""
    n = len(matrix)
    for i, pivot in enumerate(matrix):
        for j in range(i + 1, n):
            row = matrix[j]
            scale = row[i] / pivot[i]
            for k in range(i + 1, n + 2):
                row[k] -= scale * pivot[k]
    for i in reversed(range(n)):
        row = matrix[i]
        for k in (n, n + 1):
            row[k] = (row[k] - sum(row[j] * matrix[j][k] for j in range(i + 1, n))) / row[i]
    return [[row[k] for row in matrix] for k in (n, n + 1)]


def _bounded(head, local):
    limit, budget = (.15, .30) if local else (.45, 1.25)
    weights = [max(-limit, min(limit, w)) for w in head[1:]]
    scale = budget / max(budget, sum(map(abs, weights)))
    intercept = max(-limit, min(limit, head[0])) if local else max(0., min(1., head[0]))
    return [round(intercept, 9), *(round(w * scale, 9) for w in weights)]


def _center(row, layer):
    return [row[k] - m if m is not None and row.get(k) is not None else 0.
            for k, m in zip(FIELDS, layer["mean"])]


def _layer(groups, tier, parent=None):
    symbols, diverse = _support(groups)
    if not diverse:
        return None
    # Require positive and negative examples to recur across days AND names.
    for positive in (True, False):
        sample = _subset(groups, lambda r: (r["outcome"] == "target") == positive)
        if not _repeats(sample):
            return None

    centers = [None if parent and parent["mean"][i] is None else _center_if_supported(groups, name)
               for i, name in enumerate(FIELDS)]
    if all(x is None for x in centers):
        return None

    layer = dict(days=len(groups), symbols=symbols, mean=centers)
    # Centered ridge for two heads. Only the pooled intercept gets one
    # pseudo-target, one pseudo-stop and one flat day. A regime fits residuals
    # around the directional estimate, with stronger shrinkage towards zero.
    size = len(FIELDS) + 1
    matrix = [[0.] * (size + 2) for _ in range(size)]
    matrix[0][0], matrix[0][size] = (20., 0.) if parent else (3., 1.)
    for i in range(1, size):
        matrix[i][i] = 25. if parent else 8.
    for row, weight in _votes(groups):
        x = [1., *_center(row, layer)]
        target, close = _labels(row, tier)
        if parent:
            base = [1., *_center(row, parent)]
            target -= sum(a * b for a, b in zip(base, parent["target"]))
            close -= sum(a * b for a, b in zip(base, parent["close"]))
        values = [*x, target, close]
        for i, v in enumerate(x):
            if v:
                for j, u in enumerate(values):
                    matrix[i][j] += weight * v * u
    layer["target"], layer["close"] = [_bounded(h, parent is not None) for h in _solve(matrix)]
    return layer


def _train(groups, tier):
    pool = _layer(groups, tier)
    if pool is None:
        return None
    contexts = {}
    for regime in REGIMES:
        if regime != "unknown":
            sub = _subset(groups, lambda r: r["regime"] == regime)
            layer = _layer(sub, tier, pool)
            if layer:
                contexts[regime] = layer
    return dict(days=pool["days"], symbols=pool["symbols"], pool=pool, regimes=contexts)


def _predict(model, row):
    pool, context = model["pool"], model["regimes"].get(row["regime"])
    if not any(m is not None and row.get(k) is not None for k, m in zip(FIELDS, pool["mean"])):
        return None
    target, close = [0.] * (len(FIELDS) + 1), [0.] * (len(FIELDS) + 1)
    for layer in (pool, context):
        if layer:
            for i, v in enumerate([1., *_center(row, layer)]):
                target[i] += layer["target"][i] * v
                close[i] += layer["close"][i] * v
    blended = [_blend(t, c) for t, c in zip(target, close)]
    return dict(score=sum(blended), baseline=blended[0], contributions=dict(zip(FIELDS, blended[1:])),
                regime=row["regime"] if context else "pooled",
                target_index=sum(target), close_index=sum(close))


def _check(groups, tier, start):
    """Score a full held block against the identical pooled, signal-free intercept."""
    model = _train(groups[:start], tier)
    if not model:
        return None
    pool = model["pool"]
    base = _blend(pool["target"][0], pool["close"][0])
    gain, target_gain = 0., 0.
    ablation = dict.fromkeys(FIELDS, 0.)
    observed = set()
    held = groups[start:start + BLOCK]
    for row, weight in _votes(held):
        prediction = _predict(model, row)
        if prediction is None:
            return None
        target, close = _labels(row, tier)
        actual = _blend(target, close)
        error = prediction["score"] - actual
        gain += weight * ((base - actual) ** 2 - error ** 2)
        target_gain += weight * ((target - pool["target"][0]) ** 2 - (target - prediction["target_index"]) ** 2)
        # Fixed-model omission, not a refit. Correlated fields can share credit.
        for key, term in prediction["contributions"].items():
            ablation[key] += weight * ((error - term) ** 2 - error ** 2)
        observed.update(k for k, m in zip(FIELDS, pool["mean"]) if m is not None and row.get(k) is not None)
    return dict(start=held[0][0]["day"], through=held[-1][0]["day"],
                target_gain=target_gain / BLOCK, gain=gain / BLOCK,
                ablation={k: v / BLOCK if k in observed else None for k, v in ablation.items()})


def _evaluate(groups, tier):
    # Up to four recent disjoint blocks. No hyperparameter search, fold
    # selection, or dropping a day on which prediction was unavailable.
    count = min(CHECKS, max(0, (len(groups) - MIN_DAYS) // BLOCK))
    start = len(groups) - count * BLOCK
    checks = [_check(groups, tier, i) for i in range(start, len(groups), BLOCK)]
    passed = (count >= 2 and all(checks) and _support(groups[start:])[1]
              and all(checks[-1][metric] > 0 and sum(c[metric] for c in checks) > 0
                      and sum(c[metric] > 0 for c in checks) > count / 2 for metric in ("target_gain", "gain")))
    model = _train(groups, tier) if passed else None
    return model, checks


def _recurring(groups):
    """Descriptive flags only. Compare day-balanced returns in two disjoint periods."""
    flags = {}
    for name, threshold in INTERACTIONS.items():
        periods = []
        for half in (groups[:len(groups) // 2], groups[len(groups) // 2:]):
            active = _subset(half, lambda r: r.get(name) is not None and r[name] >= threshold)
            other = _subset(half, lambda r: r.get(name) is not None and r[name] < threshold)
            if not _support(active, 5)[1] or not _support(other, 5)[1]:
                break
            # A few extreme returns cannot create a flag without recurrent losses.
            losses = sum(sum(r["net_return"] for r in group) < 0 for group in active)
            avg = sum(r["net_return"] * w for r, w in _votes(active)) / len(active)
            control = sum(r["net_return"] * w for r, w in _votes(other)) / len(other)
            if losses <= len(active) / 2 or avg >= min(0., control):
                break
            periods.append(dict(days=len(active), losing_days=losses, mean=avg, comparison=control))
        if len(periods) == 2:
            flags[name] = dict(at_least=threshold, periods=periods)
    return flags


def diagnostics(rows, tier):
    """Report support even before model eligibility. No field here authorizes trading.

    Positive omission_gain means removing that term increased held-out error.
    Omitted fields without held-forward support have an unknown effect, not zero.
    """
    if tier not in TARGET:
        raise ValueError("unknown strategy")
    sides = {}
    for side, groups in _groups(rows).items():
        model, checks = _evaluate(groups, tier)
        signals = {}
        for k in FIELDS:
            known = _subset(groups, lambda r: r.get(k) is not None)
            tested = [c["ablation"][k] for c in checks if c and c["ablation"][k] is not None]
            ablation = sum(tested) / len(tested) if tested and all(checks) else None
            signals[k] = dict(days=len(known), symbols=_support(known)[0],
                              tested_blocks=len(tested), omission_gain=ablation)
        sides[side] = dict(days=len(groups), symbols=_support(groups)[0], passed=model is not None,
                           blocks=checks, signals=signals, recurring_losses=_recurring(groups))
    return dict(tier=tier, version=VERSION, promotion_eligible=False, sides=sides)


def fit(rows, tier):
    """Return a research candidate only. Promotion needs independent future evidence."""
    try:
        if tier not in TARGET:
            return None
        sides = {}
        for side, groups in _groups(rows).items():
            model, _ = _evaluate(groups, tier)
            if not model:
                return None
            sides[side] = model
        table = dict(version=VERSION, tier=tier, fields=list(FIELDS), sides=sides)
        return table if valid(table, tier) else None
    except ERRORS:
        return None


def _counts(layer, minimum):
    days, symbols = layer["days"], layer["symbols"]
    return (type(days) is int and minimum <= days <= 1000000
            and type(symbols) is int and MIN_SYMBOLS <= symbols <= days * 3)


def _valid_layer(layer, parent=None):
    if (not isinstance(layer, dict) or set(layer) != {"days", "symbols", "mean", "target", "close"}
            or not _counts(layer, MIN_DAYS)
            or parent and (layer["days"] > parent["days"] or layer["symbols"] > parent["symbols"])):
        return False
    means = layer["mean"]
    if (not isinstance(means, list) or len(means) != len(FIELDS)
            or not any(m is not None for m in means)
            or any(m is not None and (not _number(m, 0, 1) or parent and parent["mean"][i] is None)
                   for i, m in enumerate(means))):
        return False
    limit, budget = (.15, .30) if parent else (.45, 1.25)
    for head in (layer["target"], layer["close"]):
        if (not isinstance(head, list) or len(head) != len(FIELDS) + 1
                or not (_number(head[0], -limit, limit) if parent else _number(head[0], 0, 1))
                or any(not _number(w, -limit, limit) or (m is None and w != 0)
                       for m, w in zip(means, head[1:]))
                or sum(map(abs, head[1:])) > budget + 1e-8):
            return False
    return True


def valid(table, tier):
    """Validate the closed schema and numerical bounds inside the caller's sealed fit."""
    try:
        if (tier not in TARGET or not isinstance(table, dict)
                or set(table) != {"version", "tier", "fields", "sides"} or table["version"] != VERSION
                or table["tier"] != tier or table["fields"] != list(FIELDS)
                or not isinstance(table["sides"], dict) or set(table["sides"]) != set(SIDES)):
            return False
        for model in table["sides"].values():
            if (not isinstance(model, dict) or set(model) != {"days", "symbols", "pool", "regimes"}
                    or not _counts(model, MIN_DAYS + 2 * BLOCK) or not _valid_layer(model["pool"])
                    or any(model[k] != model["pool"][k] for k in ("days", "symbols"))
                    or not isinstance(model["regimes"], dict)
                    or not set(model["regimes"]) <= set(REGIMES) - {"unknown"}
                    or any(not _valid_layer(layer, model["pool"]) for layer in model["regimes"].values())):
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
    """Stick with original order on ties. Abstain on a partial or unscorable slate."""
    if (not isinstance(table, dict) or not valid(table, table.get("tier"))
            or not isinstance(rows, (tuple, list)) or len(rows) != 3):
        return None
    scores = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != 2 or row[0] not in SIDES or not _features(row[1]):
            return None
        prediction = _predict(table["sides"][row[0]], row[1])
        if prediction is None:
            return None
        scores.append(prediction["score"])
    return max(range(3), key=scores.__getitem__)
