"""Predeclared paper challengers. Fit on completed earlier periods only, never on a test slate."""
from __future__ import annotations

from collections import Counter, defaultdict
from math import isfinite, sqrt

TARGET = {"main": .30, "fallback": .04}
STOP = {"main": .10, "fallback": .02}
SIDES = ("long", "short")
FEATURES = ("remaining", "safety", "persistence", "retention")
ARMS = dict(A="original_order", B="remaining", C="safety", D="target_probability",
            E="persistence", F="positive_close_on_miss", G="head_to_head")
MIN_DAYS, MIN_SYMBOLS, MIN_BAND, PRIOR_DAYS = 20, 5, 5, 10
MAX_WEIGHT = .20


def activity_discount(matched_volume):
    """Penalize thin same-clock participation without extrapolating a volume spike."""
    if type(matched_volume) not in (int, float) or not isfinite(matched_volume) or matched_volume < 0:
        return 1.
    return sqrt(min(1., matched_volume))


def _band(row, closing):
    fields = ("retention", "safety") if closing else ("remaining", "safety", "persistence")
    if any(row.get(k) is None for k in fields):
        return None
    return int(sum(row[k] for k in fields) >= .5 * len(fields))


def _response(row, key, target):
    """Use target misses as the denominator, including stops. Close returns require a closing exit."""
    event, net = row["outcome"], row.get("net_return")
    if event == "unmeasured":
        return None
    if key == "target" or key == "stop":
        return float(event == key)
    if key == "giveback":
        return row.get("gave_back") if event != "target" else None
    if key == "expected_net":
        return net
    if event == "target":
        return None
    if key == "positive_close":
        return 0. if event == "stop" else (float(net > 0) if net is not None else None)
    if key == "close_return":
        return net if event == "neither" else None
    if key == "target_fraction":
        if event == "stop":
            return 0.
        return max(0., min(1., net / target)) if net is not None else None
    raise ValueError("unknown forecast")


def _average(values, minimum):
    # Each day carries one vote, split across its observed candidates. Refuse
    # a forecast when a single name accounts for over one fifth of the weight.
    dates = defaultdict(list)
    for day, ticker, value in values:
        if value is not None:
            dates[day].append((ticker, value))
    n = len(dates)
    if n < minimum:
        return None
    weights, total = Counter(), 0.
    for group in dates.values():
        for symbol, value in group:
            weights[symbol] += 1 / len(group)
            total += value / len(group)
    if len(weights) < MIN_SYMBOLS or max(weights.values()) > n * MAX_WEIGHT + 1e-9:
        return None
    return n, total / n


def fit(earlier, tier, *, bars=False):
    """Train each side solely on its own original directional roster, one ticker vote per date."""
    tables = {}
    for side in SIDES:
        directional = [r for r in earlier if r["group"] == side and r["side"] == side]
        gaps = {r["day"] for r in directional if r["outcome"] == "unmeasured"}
        rows = [r for r in directional if r["day"] not in gaps]
        cells = {0: {}, 1: {}}
        for key in ("target", "stop", "positive_close", "target_fraction", "close_return", "giveback", "expected_net"):
            if bars and key in ("giveback", "expected_net"):
                continue
            closing = key not in ("target", "stop", "expected_net")
            samples = []
            for row in rows:
                band = _band(row, closing)
                if band is None:
                    continue
                value = _response(row, key, TARGET[tier])
                if key in ("expected_net", "close_return") and value is not None:
                    # Bound the effect of a gap in training only. Keep actual losses in evaluation.
                    value = min(TARGET[tier], max(-STOP[tier], value))
                samples.append((band, (row["day"], row["symbol"], value)))
            prior = _average([x for _, x in samples], MIN_DAYS)
            if prior is None:
                continue
            for b in cells:
                local = _average([x for label, x in samples if label == b], MIN_BAND)
                if local is None:
                    continue
                n, mean = local
                # Smooth event frequencies so an all-stop or all-target sample
                # cannot imply certainty. Target and stop share three outcomes.
                classes = (3 if key in ("target", "stop")
                           else 2 if key in ("giveback", "positive_close") else 0)
                pseudo = 1 if classes else 0
                cells[b][key] = (mean * n + prior[1] * PRIOR_DAYS + pseudo) / (n + PRIOR_DAYS + classes)
        tables[side] = dict(days=len({r["day"] for r in rows}), symbols=len({r["symbol"] for r in rows}),
                            cells={str(k): v for k, v in cells.items()})
    return tables


def forecast(row, table):
    cells = table[row["side"]]["cells"]
    result = {}
    for closing in (False, True):
        cell = cells.get(str(_band(row, closing)), {})
        for key, value in cell.items():
            if (key in ("target", "stop", "expected_net")) != closing:
                result[key] = value
    return result


def choose(slate, table):
    """Pure decision step. Neither availability of later quotes nor any realized result is an input."""
    predictions = [forecast(row, table) for row in slate]
    selections = {"A": 1}
    scores = {}
    for arm, field in ARMS.items():
        if arm in ("A", "G"):
            continue
        values = [p.get("target" if arm == "D" else "positive_close") if arm in ("D", "F") else row.get(field)
                  for row, p in zip(slate, predictions)]
        if all(v is not None and isfinite(v) for v in values):
            scores[arm] = values
            selections[arm] = 1 + max(range(len(values)), key=values.__getitem__)
    duels = []
    if len(scores) == 5:
        # Compare every pair. Target probability is primary. Break probability
        # ties with survival, profitable close and retained target, then the
        # equal-weight feature vote. Use a metric only if all finalists have it.
        optional = [k for k in ("target_fraction", "expected_net", "giveback")
                    if all(k in p for p in predictions)]
        vectors = [(p["target"], -p["stop"], p["positive_close"],
                    *(-p[k] if k == "giveback" else p[k] for k in optional),
                    sum(row[k] for k in ("remaining", "safety", "persistence")), -row["rank"])
                   for p, row in zip(predictions, slate)]
        wins = [0] * len(slate)
        for i, left in enumerate(vectors):
            for j in range(i + 1, len(slate)):
                winner = i if left > vectors[j] else j
                wins[winner] += 1
                duels.append([i+1, j+1, winner+1])
        selections["G"] = 1 + wins.index(max(wins))
    return dict(picks=selections, forecasts=predictions, duels=duels)
