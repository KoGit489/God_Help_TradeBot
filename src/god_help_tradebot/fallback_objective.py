"""Causal fallback priorities. Scores compare observable setups, never predict a fill.

Only prices and volume available at the decision enter the ranking. The same
calculation runs on the monitor, the independent observer and dated replays.
"""
from __future__ import annotations

from math import sqrt

from .exits import FALLBACK_STOP, FALLBACK_TARGET
from .selection_policy import RANK_WEIGHTS
from .target_objective import priority

STOP, TARGET = float(FALLBACK_STOP), float(FALLBACK_TARGET)


def _bounded(value):
    return max(0., min(1., value))


def _support(value, reference):
    """Half credit at the existing objective, diminishing returns beyond it."""
    return 1 - reference / (max(value, 0.) + reference)


def path_evidence(samples, intervals, volume, current):
    """Signed volume participation and largest observed adverse moves by side.

    Volume deltas belong to the sampled interval. They do not identify buyers
    or sellers and unchanged prices carry no directional information.
    """
    if not current or len(intervals) < 2 or not volume:
        return dict(path_minutes=0, signed_activity=None, long_drawdown=None, short_drawdown=None,
                    sampled_high=None, sampled_low=None)
    high = low = samples[0][1]
    drawdown = rebound = 0.
    signed = 0
    for earlier, later in intervals:
        price = later[1]
        high, low = max(high, price), min(low, price)
        drawdown = max(drawdown, 1 - price / high)
        rebound = max(rebound, price / low - 1)
        signed += ((price > earlier[1]) - (price < earlier[1])) * (later[2] - earlier[2])
    return dict(path_minutes=samples[-1][0] - samples[0][0], signed_activity=signed / volume,
                long_drawdown=drawdown, short_drawdown=rebound, sampled_high=high, sampled_low=low)


def objectives(snapshot, evidence, side, profile, remaining_minutes):
    """Rank room for the target, sustained directional flow and stop survival.

    The day range and verified prior range supply scale, never direction. The
    sampled impulse must persist through the current observation to receive
    credit. A short remaining clock discounts the impulse instead of projecting
    a minute's price move all the way to the close.
    """
    e = evidence
    long = side == "long"
    sign = 1 if long else -1
    price = snapshot.price
    sources = [(snapshot.day_high - snapshot.day_low) / price]
    if e["prior_session_range"] is not None:
        sources.append(e["prior_session_range"] / 100)
    broad = sum(_support(v, TARGET) for v in sources) / len(sources)
    coverage = min(1., e["intervals"] / 3) if e["active"] else 0.
    sustained = 0.
    resilience = .5
    participation = [.5 if not e["active"] else (1 + sign * e["signed_activity"]) / 2]
    relative = e["matched_volume"] if e["matched_volume"] is not None else e["relative_volume"]
    participation.append(_support(relative, 1.))
    agreement = []
    if e["market_strength"] is not None:
        agreement.append(_bounded(.5 + sign * e["market_strength"] / (200 * STOP)))
    if e["active"]:
        participation.append(_support(e["volume_pulse"], 1.))
        agreement.extend(((1 + sign * e["trend"]) / 2,
                          _bounded(.5 + sign * (price / e["interval_vwap_proxy"] - 1) / (2 * STOP))))
        origin = e["sampled_low"] if long else e["sampled_high"]
        sustained = max(0., sign * (price / origin - 1))
        adverse = e["long_drawdown" if long else "short_drawdown"]
        resilience = STOP / (STOP + adverse)
    elif e["from_open"] is not None:
        # A mandatory sparse pick retains the observed open, never a stale tape.
        sustained = max(0., sign * e["from_open"])
        agreement.append(_bounded(.5 + sign * e["from_open"] / (2 * STOP)))
    direction = sum(agreement) / len(agreement) if agreement else .5
    flow = sum(participation) / len(participation)
    horizon = min(1., max(0., remaining_minutes) / max(1, e["path_minutes"]))
    room = (broad + _support(sustained * horizon, TARGET)) / 2
    # Reuse the same three predeclared volume/continuation blends as the
    # opening search. No extra parameters selected from recent trade outcomes.
    components = flow, direction, room, e["quality"]
    strength = sum(w * value for w, value in zip(RANK_WEIGHTS[profile], components))
    target = strength * sqrt(room * resilience) * (.5 + .5 * coverage)
    close = (direction + resilience + e["quality"] + _bounded(sustained * horizon / TARGET)) / 4
    return dict(e, target_pct=TARGET, stop_pct=STOP, selection_profile=profile,
                target_score=target, close_score=close, target_room=room, resilience=resilience,
                coverage=coverage, flow_support=flow, directional_support=direction,
                before_depth=priority(target, close))


def execution_priority(evidence, score, friction, distance, liquidity):
    """Re-evaluate both objectives against observed depth and round-trip costs.

    Costs and a move away from the screened price consume the much smaller stop
    budget. Every usable book can still compete, including mandatory reserves.
    """
    cost = STOP / (STOP + friction)
    stability = STOP / (STOP + distance)
    factor = (1 + cost + stability + liquidity) / 4
    target = evidence.get("target_score", score) * factor
    close = evidence.get("close_score", score) * factor
    return priority(target, close)
