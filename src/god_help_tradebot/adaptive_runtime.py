"""Shared paper and recorded-replay ranking. No fitting, network or file reads."""
from datetime import date
from functools import lru_cache
import json
from math import isfinite

from . import market_context, ranking_runtime as prior, signal_features
from .schedule import EASTERN


@lru_cache(maxsize=8)
def _parse(text, tier):
    from .adaptive_fit import valid_model
    if not valid_model(text, tier):
        raise ValueError("unverified adaptive ranking")
    return json.loads(text)


def _ready(config, tier, when):
    if not config.timed_trailing_mode or not config.paper_mode or when.utcoffset() is None:
        return None
    model = _parse(getattr(config, tier + "_rank_model"), tier)
    return model if date.fromisoformat(model["through"]) < when.astimezone(EASTERN).date() else None


def inputs(tier, pick, side, when, context):
    if tier == "main":
        snapshot = pick.candidate.snapshot
        symbol = snapshot.symbol
        fields = signal_features.main(snapshot, side)
    else:
        symbol = pick.symbol
        fields = signal_features.fallback(pick, when)
    extra = market_context.fields(context, symbol, side, tier) if context else dict.fromkeys(market_context.FIELDS)
    return {**fields, **extra}


def describe(config, tier, pick, side, when, *, preferred=False, context=None):
    result = prior.describe(config, tier, pick, side, when, preferred=preferred)
    if result is None:
        return None
    result["market"] = (market_context.fields(context, result["symbol"], side, tier)
                        if context else dict.fromkeys(market_context.FIELDS))
    if context:
        result["rotation"] = context.get("rotation", {})
    if preferred and getattr(config, tier + "_ranking") == 8:
        from .adaptive_model import explain
        model = _ready(config, tier, when)
        if model:
            result.update(through=model["through"], explanation=explain(
                model["table"], side, {**result["fields"], **result["market"]}))
    return result


def main_choice(work, ranked, priority, config, when, context=None):
    if config.main_ranking != 8:
        return prior.main_choice(work, ranked, priority, config, when)
    try:
        from .adaptive_model import choose
        model = _ready(config, "main", when)
        if not model or len(work) < 3:
            return None
        names = {}
        first = priority(work[0])
        for key in work:
            if priority(key) != first:
                break
            names.setdefault(key[0], key)
            if len(names) == 3:
                break
        if len(names) != 3:
            return None
        keys, slate = list(names.values()), []
        for key in keys:
            side = "short" if key[1] in ("fade", "loser") else "long"
            slate.append((side, inputs("main", ranked[key], side, when, context)))
        index = choose(model["table"], slate)
        return keys[index] if index is not None else None
    except prior.INVALID:
        return None


def fallback_choice(viable, config, when, context=None):
    if config.fallback_ranking != 8:
        return prior.fallback_choice(viable, config, when)
    try:
        from .adaptive_model import choose
        model = _ready(config, "fallback", when)
        if (not model or len(viable) != 3 or len({p.symbol for _, p in viable}) != 3
                or len({p.strategy == "participation" for _, p in viable}) != 1
                or not all(isfinite(score) for score, _ in viable)):
            return None
        options = sorted(viable, key=lambda pair: -pair[0])
        index = choose(model["table"], [(p.side, inputs("fallback", p, p.side, when, context))
                                        for _, p in options])
        return options[index] if index is not None else None
    except prior.INVALID:
        return None
