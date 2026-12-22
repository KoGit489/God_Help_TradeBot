"""One-tier paper ranking experiments within recorded execution research."""
from __future__ import annotations

from hashlib import sha256
import json

from .finalist_models import ARMS as ORIGINAL_ARMS
from .ranking_evidence import FAMILY

ARMS = {**ORIGINAL_ARMS, "H": "adaptive_signals"}
TIERS = ("main", "fallback")
KEYS = tuple(k for t in TIERS for k in (t + "_ranking", t + "_rank_model"))
LEARNED = (3, 5, 6, 7)
RULES = "recorded-paper-finalists-v2"
POLICY = dict(rules=RULES, arms=ARMS, tiers=list(TIERS), one_change=True, shadow_pairs=10,
              family=FAMILY, prior_only=True, requires_execution=True, diagnostics_can_promote=False)


def valid(values):
    for tier in TIERS:
        arm, text = values.get(tier + "_ranking"), values.get(tier + "_rank_model")
        if type(arm) is not int or arm not in range(len(ARMS)) or not isinstance(text, str):
            return False
        if arm in LEARNED:
            from .ranking_fit import valid_model
            if not valid_model(text, tier, arm):
                return False
        elif text:
            return False
    return True


def change(previous, candidate):
    """A new H vintage must earn a fresh promotion like any other challenger."""
    diff = {k for k in previous.keys() | candidate.keys() if previous.get(k) != candidate.get(k)}
    if not diff.intersection(KEYS):
        return None
    for tier in TIERS:
        arm = tier + "_ranking"
        if arm in diff and diff <= {arm, tier + "_rank_model"}:
            return tier
        key = tier + "_rank_model"
        if diff == {key} and previous[arm] == 7:
            from .signal_fit import extends
            if extends(previous[key], candidate[key], tier):
                return tier
    raise ValueError("ranking trial must isolate one tier")


def variants(root, previous, before):
    """Challenge the incumbent in one dimension. No combinations with signal, timing or other tier changes."""
    from .ranking_fit import freeze, valid_model
    from . import signal_fit
    for tier in TIERS:
        table = freeze(root, tier, before)
        for i, arm in enumerate(ARMS):
            if i == 7:
                model = signal_fit.freeze(root, tier, before)
                if previous[tier + "_ranking"] == i and not signal_fit.extends(
                        previous[tier + "_rank_model"], model, tier):
                    continue
                yield tier, arm, ({**previous, tier + "_ranking": i, tier + "_rank_model": model}
                                  if model else None)
                continue
            if i == previous[tier + "_ranking"]:
                continue
            if i in LEARNED and not valid_model(table, tier, i):
                yield tier, arm, None
                continue
            yield tier, arm, {**previous, tier + "_ranking": i, tier + "_rank_model": table if i in LEARNED else ""}


def bound(root, previous, params, before, *, offline=False):
    # Never refit or replace an already validated incumbent in the other tier.
    tier = change(previous, params)
    if not tier or not params[tier + "_rank_model"]:
        return True
    from .ranking_fit import bound as verified, freeze
    if params[tier + "_ranking"] == 7:
        from .signal_fit import bound as verified, freeze
    # The worker re-reads the immutable daily evidence before publication.
    # The paper loop only checks the sealed artifact against the current manifest.
    if offline and freeze(root, tier, before) != params[tier + "_rank_model"]:
        return False
    return verified(root, params[tier + "_rank_model"], tier, before, params[tier + "_ranking"])


def _identity(values):
    encoded = json.dumps([RULES, {key: values[key] for key in KEYS}], sort_keys=True)
    return sha256(encoded.encode()).hexdigest()


def trace(config, decisions):
    # Serialize tuples consistently in memory and after a replay-cache round trip.
    return dict(identity=_identity(vars(config)), decisions=[list(r) for r in decisions])


def traced(tier, previous, params, part, *, required=False):
    """An improvement must follow a genuine ranking switch in the relevant tier."""
    switched = {}
    for label, parameters in (("baseline", previous), ("candidate", params)):
        result = part[label]
        recorded = result["ranking_trace"]
        if recorded["identity"] != _identity(parameters):
            return False
        seen = set()
        for day, group, arm, winner, prior in recorded["decisions"]:
            if (day not in result["by_day"] or group not in TIERS or (day, group) in seen
                    or type(arm) is not int or not arm or arm != parameters[group + "_ranking"]):
                return False
            seen.add((day, group))
            if group == tier and winner != prior:
                switched[label, day] = winner
    if not required:
        return True
    a, b = ({r["day"]: (r["symbol"], r["direction"]) for r in part[k]["logger_evidence"]["rows"]
             if r["main"] is (tier == "main")} for k in ("baseline", "candidate"))
    # Either side can be the ranker that displaced the original order. Its
    # own fill must match the switch, even when A is the returning challenger.
    return all(switched.get(("baseline", day)) == a[day][0] or switched.get(("candidate", day)) == b[day][0]
               for day in a.keys() & b.keys() if a[day] != b[day])


def eligible(previous, params, training, parts, stress, evidence):
    """Validate identity, actual decisions, chronology, and independent evidence again at handoff."""
    from .ranking_evidence import assess, enough_shadow, training_improved
    tier = change(previous, params)
    if not tier:
        return evidence is None
    first = min(training["baseline"]["by_day"])
    for values in (previous, params):
        for group in TIERS:
            text = values[group + "_rank_model"]
            if text and json.loads(text)["through"] >= first:
                return False
    if (not training_improved(tier, training["baseline"], training["candidate"])
            or not all(traced(tier, previous, params, part, required=True) for part in (training, *parts))
            or not all(traced(tier, previous, params, part) for part in stress)
            or not enough_shadow(tier, parts[-1]["baseline"], parts[-1]["candidate"])):
        return False
    checks = assess(tier, parts)
    return checks["passed"] and checks == evidence
