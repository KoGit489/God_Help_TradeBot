"""Fixed decision-time inputs shared by the paper challenger and its replays.

Numbers are on [0, 1]. Missing observations stay None, including interactions
with missing operands. No rank, score, fill, subsequent quote or outcome enters
these calculations. Callers validate the nomination time before extraction.

The first four inputs retain their existing strategy-specific definitions.
The two volume ratios have different denominators (same-clock and daily).
Strength is the side-aligned stock return relative to SPY/QQQ in percentage
points. Regimes describe the benchmark in the direction of the trade: 'up'
is a tailwind, including a falling benchmark for a short. A latest quote and
a completed five-minute window may disagree, so older records without the
matched benchmark cannot be assigned a regime from the latest price.
"""
from __future__ import annotations

from dataclasses import replace
from math import isfinite

from .fallback_features import features as fallback_inputs
from .finalist_models import FEATURES, SIDES, STOP, TARGET
from .schedule import EASTERN, get_trading_session
from .orderflow import market_time
from .selection_signals import MAX_HISTORY, MIN_HISTORY, SELECTION_RULES, validate, window

FIELDS = (*FEATURES, "matched_volume", "relative_volume", "strength", "extension",
          "failed_breakout", "rejection_proxy", "exhaustion", "weak_survival_extension", "volume_strength")
REGIMES = ("up", "down", "neutral", "unknown")
QUIET_PCT = .25  # Same 25-basis-point scale as the existing market diagnostics.
_INVALID = (ValueError, TypeError, AttributeError, ArithmeticError, KeyError, RuntimeError)


def _empty():
    return dict.fromkeys(FIELDS) | {"regime": "unknown"}


def _number(value):
    try:
        return float(value) if type(value) in (int, float) and isfinite(value) else None
    except OverflowError:
        return None


def _ratio(value):
    value = _number(value)
    return value / (1 + value) if value is not None and value >= 0 else None


def _fallback_rejection(side, price, evidence):
    """Test an observed move beyond the completed opening range, then a return.

    A held break scores zero. Without an observed break there is no test.
    """
    if evidence.get("active") is not True:
        return None
    low, high, bottom, top = (_number(evidence.get(k)) for k in
                              ("opening_low", "opening_high", "sampled_low", "sampled_high"))
    if (None in (low, high, bottom, top) or not 0 < low < high
            or not 0 < bottom <= price <= top):
        return None
    if side == "long" and top > high:
        return float(price <= high)
    if side == "short" and bottom < low:
        return float(price >= low)
    return None


def _signals(tier, side, base, price, low, high, matched, relative, strength, benchmark, rejection):
    result = _empty()
    for key in FEATURES:
        value = _number(base.get(key))
        if value is not None and 0 <= value <= 1:
            result[key] = value
    sign = 1 if side == "long" else -1
    result["matched_volume"] = _ratio(matched)
    # A fallback tape records zero when its daily average denominator is missing.
    relative = _number(relative)
    if relative is not None and relative > 0:
        result["relative_volume"] = _ratio(relative)
    strength, benchmark = _number(strength), _number(benchmark)
    if strength is not None:
        result["strength"] = .5 + .5 * sign * strength / (100 * STOP[tier] + abs(strength))
        if result["matched_volume"] is not None:
            result["volume_strength"] = result["matched_volume"] * result["strength"]
        if benchmark is not None and benchmark > -100:
            aligned = sign * benchmark
            result["regime"] = "up" if aligned > QUIET_PCT else "down" if aligned < -QUIET_PCT else "neutral"

    result["failed_breakout"] = rejection
    price, low, high = map(_number, (price, low, high))
    if None in (price, low, high) or not 0 < low <= price <= high or low == high:
        return result
    # Fraction of observed movement already consumed in this direction,
    # scaled to the strategy's bracket. No assumed order of the two extremes.
    used = price - low if sign > 0 else high - price
    retreat = high - price if sign > 0 else price - low
    extension = _ratio(used / price / TARGET[tier])
    result["extension"] = extension
    result["rejection_proxy"] = retreat / (high - low)
    # A retreat from a broad range is stronger exhaustion evidence than the
    # same proportional retreat from a narrow one. This remains a proxy.
    result["exhaustion"] = retreat / (high - low + price * TARGET[tier])
    if extension is not None and result["safety"] is not None:
        result["weak_survival_extension"] = (1 - result["safety"]) * extension
    return result


def main(snapshot, side):
    """Use the same original discovery snapshot as the existing main rankers."""
    from .ranking_runtime import main_inputs

    try:
        s = snapshot
        if (side not in SIDES or any(_number(v) is None for v in (s.price, s.day_low, s.day_high, s.change_percent))
                or not 0 < s.day_low <= s.price <= s.day_high):
            return _empty()
        # Do not allow e.g. a Boolean optional input to contribute to the
        # composite as 1.0 while it is unavailable to the single signal.
        s = replace(s, market_relative_strength=_number(s.market_relative_strength),
                    same_time_relative_volume=_number(s.same_time_relative_volume), open_price=_number(s.open_price),
                    prior_session_range=_number(s.prior_session_range), premarket_range=_number(s.premarket_range))
        relative = s.relative_volume if (_number(s.volume) or 0) > 0 and (_number(s.average_volume) or 0) > 0 else None
        rejection = s.premarket_high_rejected if side == "long" else s.premarket_low_rejected
        benchmark = s.benchmark_return_pct
        if rejection is not None or benchmark is not None:
            try:
                validate(s)
            except _INVALID:
                benchmark = rejection = None
        return _signals("main", side, main_inputs(s, side), s.price, s.day_low, s.day_high,
                        s.same_time_relative_volume, relative, s.market_relative_strength,
                        benchmark, float(rejection) if rejection is not None else None)
    except _INVALID:
        return _empty()


def fallback_raw(raw_pick_row, when):
    """Use only fields available in the fallback sidecar at nomination time."""
    try:
        row = raw_pick_row
        side, e = row["side"], row["evidence"]
        if side not in SIDES or not isinstance(e, dict) or when.utcoffset() is None:
            return _empty()
        session = get_trading_session(when.astimezone(EASTERN).date())
        if not session or not session.market_open <= when < session.exit_time:
            return _empty()
        # Earlier validated tapes predate the benchmark and its clock. Never
        # infer a market regime for them. New evidence must match this cut.
        if "selection_asof" in e or "selection_rules" in e or "benchmark_return_pct" in e:
            bounds = window(when)
            count = e.get("selection_history_days")
            if (e.get("selection_rules") != SELECTION_RULES or not bounds
                    or market_time(e.get("selection_asof")) != bounds[1]):
                e = dict(e, matched_volume=None, market_strength=None, benchmark_return_pct=None)
            elif type(count) is not int or not MIN_HISTORY <= count <= MAX_HISTORY:
                e = dict(e, matched_volume=None)
        price, low, high = (row.get(k) for k in ("signal_price", "signal_low", "signal_high"))
        base = fallback_inputs(side, e, when, session, price=price, low=low, high=high,
                               volume=row.get("signal_volume"), spread_pct=row.get("scan_spread_pct"))
        rejection = _fallback_rejection(side, price, e) if (_number(price) or 0) > 0 else None
        return _signals("fallback", side, base, price, low, high, e.get("matched_volume"),
                        e.get("relative_volume"), e.get("market_strength"), e.get("benchmark_return_pct"), rejection)
    except _INVALID:
        return _empty()


def fallback(pick, when):
    """Project onto precisely the fields persisted by shadow_capture.fallback."""
    try:
        s = pick.snapshot
        return fallback_raw(dict(side=pick.side, evidence=pick.evidence, signal_price=s.price,
                                 signal_low=s.day_low, signal_high=s.day_high, signal_volume=s.volume,
                                 scan_spread_pct=s.spread_percent if s.live_quote_available else None), when)
    except _INVALID:
        return _empty()
