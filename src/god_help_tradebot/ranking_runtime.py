"""The same finalist decisions in the paper monitor and full execution replay.

No market queries or waits. The 15-second opening study uses later quotes
that are unavailable to a pre-open decision. Use the original, validated
discovery snapshot for both fitting the execution model and applying it.
"""
from __future__ import annotations

from datetime import date
from functools import lru_cache
import json
from math import isfinite

from .fallback_features import features as fallback_inputs
from .finalist_models import FEATURES, STOP, TARGET, activity_discount, choose, fit
from .ranking_policy import ARMS, LEARNED
from .schedule import EASTERN, get_trading_session
from .screen import MarketSnapshot, reach_ready

EMPTY = fit([], "main")
INVALID = (ValueError, ArithmeticError, KeyError, TypeError, AttributeError, IndexError, RecursionError)


def main_inputs(snapshot: MarketSnapshot, side: str) -> dict[str, float | None]:
    """Fixed pre-book proxies. Input signals must already pass their as-of checks.

    The latest scan can precede the opening print. Relative strength and
    open-to-scan drift contribute only if actually observed. A screener's
    placeholder bid/ask never counts as a measured zero spread.
    """
    result = dict.fromkeys(FEATURES)
    s = snapshot
    if (side not in ("long", "short") or not reach_ready(s)
            or not all(isfinite(v) for v in (s.day_low, s.day_high, s.price, s.change_percent))
            or not 0 < s.day_low <= s.price <= s.day_high):
        return result
    long = side == "long"
    sign = 1 if long else -1
    favorable = s.price - s.day_low if long else s.day_high - s.price
    adverse = s.day_high - s.price if long else s.price - s.day_low
    risk, target = 100 * STOP["main"], 100 * TARGET["main"]
    room = max(0., min(s.prior_session_range, s.premarket_range) - 100 * favorable / s.price)
    room *= activity_discount(s.same_time_relative_volume)
    result["remaining"] = room / (room + target)
    # Use the same per-share round-trip commission and slippage as the
    # opening screen. Actual spread and availability are still checked later.
    cost = 1 / s.price + .04
    if s.live_quote_available:
        if not isfinite(s.spread_percent):
            return dict.fromkeys(FEATURES)
        cost += s.spread_percent
    result["safety"] = risk / (risk + 100 * adverse / s.price + cost)
    moves = [v for v in (s.change_percent, s.from_open_percent, s.market_relative_strength)
             if v is not None and isfinite(v)]
    strength = sum(.5 + .5 * sign * v / (risk + abs(v)) for v in moves) / len(moves)
    result["persistence"] = strength
    if s.day_high > s.day_low:
        result["retention"] = (favorable / (s.day_high - s.day_low) + strength) / 2
    return result


@lru_cache(maxsize=16)
def _model(text, tier, arm):
    from .ranking_fit import valid_model

    if not valid_model(text, tier, arm):
        raise ValueError("unusable ranking model")
    model = json.loads(text)
    return date.fromisoformat(model["through"]), model["table"]


def _winner(tier, when, arm, text, rows):
    """Return a zero-based index, or abstain without demoting an unknown."""
    if type(arm) is not int or not 1 <= arm < len(ARMS) or when.utcoffset() is None:
        return None
    table = EMPTY
    if arm in LEARNED:
        through, table = _model(text, tier, arm)
        if through >= when.astimezone(EASTERN).date():
            return None
        if arm == 7:
            from .signal_model import choose as adaptive_choice
            return adaptive_choice(table, rows)
    elif text != "":
        return None
    slate = [dict(rank=i, side=side, **fields) for i, (side, fields) in enumerate(rows, 1)]
    if len(slate) != 3 or any(x is not None and not (isfinite(x) and 0 <= x <= 1)
                              for r in slate for x in (r[k] for k in FEATURES)):
        return None
    slot = choose(slate, table)["picks"].get(tuple(ARMS)[arm])
    return slot - 1 if slot else None


def describe(config, tier, pick, side, when, *, preferred=False):
    """Explain the final choice at the original ranking clock. Never send a market request."""
    from . import signal_features

    if not (config.paper_mode and config.timed_trailing_mode and when.utcoffset() is not None):
        return None
    arm = getattr(config, tier + "_ranking")
    if tier == "main":
        fields = signal_features.main(pick.candidate.snapshot, side)
        symbol = pick.candidate.snapshot.symbol
    else:
        fields = signal_features.fallback(pick, when)
        symbol = pick.symbol
    result = dict(version=1, tier=tier, side=side, symbol=symbol, observed_at=when.isoformat(),
                  ranking=tuple(ARMS)[arm], ranking_preferred=preferred, fields=fields)
    if arm == 7 and preferred:
        from .signal_model import explain
        through, table = _model(getattr(config, tier + "_rank_model"), tier, arm)
        if through < when.astimezone(EASTERN).date():
            result.update(through=through.isoformat(), explanation=explain(table, side, fields))
    return result


def main_choice(work, ranked, priority, config, when):
    """Only the first priority class may compete. Duplicate setups get one vote per ticker."""
    if not (config.paper_mode and config.timed_trailing_mode and config.main_ranking and len(work) >= 3):
        return None
    try:
        first = priority(work[0])
        distinct = {}
        for key in work:
            if priority(key) != first:
                break
            distinct.setdefault(key[0], key)
            if len(distinct) == 3:
                break
        if len(distinct) != 3:
            return None
        keys = list(distinct.values())
        project = main_inputs
        if config.main_ranking == 7:
            from .signal_features import main as project
        rows = []
        for key in keys:
            side = "short" if key[1] in ("fade", "loser") else "long"
            rows.append((side, project(ranked[key].candidate.snapshot, side)))
        index = _winner("main", when, config.main_ranking, config.main_rank_model, rows)
        return keys[index] if index is not None else None
    except INVALID:
        return None


def fallback_choice(viable, config, when):
    """Resolve ties in executable-score order. The mandatory reserve remains last."""
    if not (config.paper_mode and config.timed_trailing_mode and config.fallback_ranking and len(viable) == 3):
        return None
    try:
        if (len({pick.symbol for _, pick in viable}) != 3
                or len({pick.strategy == "participation" for _, pick in viable}) != 1
                or not all(isfinite(score) for score, _ in viable)):
            return None
        session = get_trading_session(when.astimezone(EASTERN).date())
        options = sorted(viable, key=lambda item: -item[0])
        rows = []
        for _, pick in options:
            if config.fallback_ranking == 7:
                from .signal_features import fallback
                rows.append((pick.side, fallback(pick, when)))
                continue
            s = pick.snapshot
            fields = fallback_inputs(pick.side, pick.evidence, when, session, price=s.price,
                                     low=s.day_low, high=s.day_high, volume=s.volume,
                                     spread_pct=s.spread_percent if s.live_quote_available else None)
            rows.append((pick.side, fields))
        index = _winner("fallback", when, config.fallback_ranking, config.fallback_rank_model, rows)
        return options[index] if index is not None else None
    except INVALID:
        return None
