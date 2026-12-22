"""Additional checks on recorded full-position trials changing one tier's ranking.

The joint execution, directional, logger, holdout and stress gates still apply.
This module gives no credit to a shortlist containing the eventual winner or
to a different dollar result on the incumbent's pick.
"""
from __future__ import annotations

from collections import Counter
from datetime import date
from math import comb, fsum, isfinite

from .logger_evidence import valid_evidence

# Charge the whole grid and up to eight alternatives plus a new H or I vintage
# per tier, even if there is too little evidence to test some of them.
FAMILY = 27 + 2 * 9
SHADOW_PAIRS = 10
MIN_NAMES = 5
PREVIOUS_PERIODS = 4  # three walk-forward folds plus one untouched holdout
ERRORS = (AttributeError, KeyError, TypeError, ValueError, ArithmeticError)


def _tier_days(tier, result):
    if tier not in ("main", "fallback"):
        raise ValueError("unknown ranking tier")
    return {r["day"] for r in result["logger_evidence"]["rows"] if r["main"] is (tier == "main")}


def enough_shadow(tier, base, candidate):
    """Stop at the first sufficient prefix, without consulting returns, symbols or hits."""
    try:
        return len(_tier_days(tier, base) & _tier_days(tier, candidate)) >= SHADOW_PAIRS
    except ERRORS:
        return False


def _rows(result):
    from .historical_inputs import valid_symbol

    evidence = result["logger_evidence"]
    if (result.get("promotion_eligible", True) is not True or not valid_evidence(evidence)
            or len(evidence["rows"]) != result["trades"]):
        raise ValueError("invalid execution evidence")
    indexed = {}
    for row in evidence["rows"]:
        key = row["day"]
        net = row["net_pnl"]
        if (date.fromisoformat(key).isoformat() != key or not valid_symbol(row["symbol"])
                or len(row["symbol"]) > 20 or type(net) not in (int, float) or not isfinite(net)
                or type(row["realized_target"]) is not bool
                or row["main"] and (type(row["target"]) is not bool or type(row["stopped"]) is not bool
                                    or row["target"] and row["stopped"])
                or row["realized_target"] and not row["win"]
                or result["by_day"][key]["trades"] != 1 or result["by_day"][key]["net_pnl"] != net):
            raise ValueError("unverified trade")
        indexed[key] = row
    if list(indexed) != sorted(indexed) or set(indexed) != {
            k for k, v in result["by_day"].items() if v["trades"]}:
        raise ValueError("inconsistent fills")
    return indexed


def _pairs(tier, base, candidate):
    left, right = _rows(base), _rows(candidate)
    if base["by_day"].keys() != candidate["by_day"].keys() or not left.keys() <= right.keys():
        # A different tier may trade on the same session, but an extra fill
        # on a later date can never make up for skipping an incumbent day.
        raise ValueError("lost participation")
    common = _tier_days(tier, base) & _tier_days(tier, candidate)
    return [(left[k], right[k]) for k in sorted(common)]


def _hit(row):
    # Require both a take-profit trigger and the entire realized target.
    # A profitable closing-minute fill cannot substitute for either.
    trigger = row["target"] if row["main"] else row["exit_trigger"] == "take_profit_order"
    return trigger and row["realized_target"]


def _stopped(row):
    from .monitor import FORCED_EXIT_TRIGGERS
    return row["stopped"] if row["main"] else row["exit_trigger"] in FORCED_EXIT_TRIGGERS


def _period(pairs):
    switched = [(a, b) for a, b in pairs if (a["symbol"], a["direction"]) != (b["symbol"], b["direction"])]
    gains = [b["symbol"] for a, b in switched if _hit(b) and not _hit(a)]
    losses = sum(_hit(a) and not _hit(b) for a, b in switched)
    deltas = [b["net_pnl"] - a["net_pnl"] for a, b in switched]
    report = dict(paired=len(pairs), changed=len(switched), gained=len(gains), lost=losses,
                  extra_stops=sum(_stopped(b) - _stopped(a) for a, b in switched),
                  net_change=fsum(deltas), changed_pick_net=fsum(b["net_pnl"] for _, b in switched),
                  largest_gain=max(deltas, default=0.))
    report["improved"] = (len(gains) > losses and report["net_change"] > 0
                          and report["changed_pick_net"] > 0 and report["extra_stops"] <= 0)
    return report, gains


def training_improved(tier, baseline, candidate):
    """Filter training variants before choosing one to test on unseen sessions."""
    try:
        report, _ = _period(_pairs(tier, baseline, candidate))
        return report["improved"]
    except ERRORS:
        return False


def threshold(attempt):
    """A summable budget across ranking selections, including failed ones."""
    if type(attempt) is not int or not 1 <= attempt <= 1_000_000:
        raise ValueError("invalid selection count")
    return .045 if attempt == 1 else .005 / (attempt * (attempt - 1))


def reserve(root, version):
    """Spend once before seeing the holdout. Restarts cannot buy another look."""
    from .locked_validation import _load, _seal
    folder = root / "ranking-trials"
    for attempt in range(1, 1_000_001):
        path = folder / f"{attempt:07d}.json"
        if not path.exists() and any(folder.glob("*.json")) and any(
                p.name > path.name for p in folder.glob("*.json")):
            raise ValueError("missing trial receipt")
        receipt = _load(path) if path.exists() else _seal(path, dict(attempt=attempt, version=version))
        if receipt["attempt"] != attempt:
            raise ValueError("misplaced trial")
        if receipt["version"] == version:
            return attempt
    raise ValueError("exhausted ranking trials")


def authorized(root, promotion):
    from .locked_validation import _load
    try:
        evidence = promotion["evidence"].get("ranking_evidence")
        if evidence is None:
            return True
        attempt = evidence["attempt"]
        return (evidence["threshold"] == threshold(attempt)
                and _load(root / "ranking-trials" / f"{attempt:07d}.json")
                == dict(attempt=attempt, version=promotion["version"]))
    except (*ERRORS, OSError):
        return False


def assess(tier, parts, *, attempt=1):
    """Recompute uplift on the one selected ranking from disjoint non-training dates."""
    report = dict(tier=tier, passed=False, family=FAMILY, required_shadow_pairs=SHADOW_PAIRS, attempt=attempt)
    try:
        report["threshold"] = threshold(attempt)
        if len(parts) != PREVIOUS_PERIODS + 1:
            raise ValueError("wrong period count")
        periods, names, last = [], Counter(), ""
        for part in parts:
            base, cand = part["baseline"], part["candidate"]
            days = base["by_day"]
            if (part.get("promotion_eligible", True) is not True or not days or min(days) <= last
                    or any(date.fromisoformat(k).isoformat() != k for k in days)):
                raise ValueError("invalid evaluation dates")
            last = max(days)
            result, gained = _period(_pairs(tier, base, cand))
            names.update(gained)
            periods.append(result)
        # An outcome-changing date contributes one sign. Concordant pairs
        # supply no directional vote and repeated stress paths supply no dates.
        wins = sum(names.values())
        losses = sum(p["lost"] for p in periods)
        n = wins + losses
        tail = sum(comb(n, i) for i in range(wins, n + 1)) / 2**n
        adjusted = min(1., FAMILY * tail)
        diverse = len(names) >= MIN_NAMES and max(names.values()) * MIN_NAMES <= wins
        prior = sum(p["improved"] for p in periods[:-1])
        net = fsum(p["net_change"] for p in periods)
        # A single extraordinary session must not explain the entire gain.
        robust = net > max(p["largest_gain"] for p in periods)
        report.update(periods=periods, gained=wins, lost=losses, winning_names=len(names),
                      diverse=diverse, positive_without_best_day=robust, improved_prior_periods=prior,
                      adjusted_tail=adjusted)
        report["passed"] = (prior >= 2 and diverse and robust and adjusted <= report["threshold"]
                            and sum(p["extra_stops"] for p in periods) <= 0
                            and all(p["gained"] >= p["lost"] for p in periods)
                            and periods[-1]["paired"] >= SHADOW_PAIRS and periods[-1]["improved"])
    except ERRORS:
        report["invalid"] = True
    return report
