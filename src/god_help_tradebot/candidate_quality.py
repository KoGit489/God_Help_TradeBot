"""Fixed decision-time checks shared by the paper monitor and replays.

All *_pct values are percentage points. Remaining is the existing bounded
finalist feature, not a probability. Prices are unrounded distances from the
scan mark for diagnosis only. The broker bracket uses the actual fill.
"""
from __future__ import annotations

from math import isfinite

from . import signal_features
from .execution_evidence import entry_report_known, source_time
from .finalist_models import SIDES, STOP, TARGET
from .market_context import discovery_points
from .schedule import EASTERN, get_trading_session
from .screen import reach_ready
from .selection_signals import validate, validate_reach, without_signals

RULES = "directional-target-room-v1"
MAX_DISCOUNT = .10
_INVALID = (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError)


def _unknown(tier, reason="invalid_input"):
    return dict(rules=RULES, status="unknown", defer=False, multiplier=1., reasons=[reason],
                target_pct=100 * TARGET[tier], stop_pct=100 * STOP[tier],
                target_price=None, stop_price=None, target_distance_pct=None,
                range_pct=None, used_pct=None, required_range_pct=None,
                remaining=None, remaining_pct=None, shortfall_pct=None,
                directional_change_pct=None, flow="unknown", acceleration=None)


def _finite(value):
    return type(value) in (float, int) and isfinite(value)


def _observed(row):
    return (isinstance(row, dict) and row.get("complete", True) is True
            and all(row.get(key, False) is False for key in ("partial", "delayed", "synthetic", "inferred"))
            and not row.get("delay_minutes"))


def _flow(context, symbol, price, sign, when):
    """Use only three consecutive scans, including the decision scan.

    Compare side-aligned percentage points per minute on the same price
    basis. A faster *decline* or a single bounce cannot confirm continuation.
    Require both moves and the increase over the shorter interval to clear
    the existing quiet-market band. No interpolation across a missing scan.
    """
    unknown = ("unknown", None)
    try:
        scans = discovery_points(context, when)
        if not scans:
            return unknown
        stamps, values = [], []
        for scan in scans:
            stamp = source_time(scan["time"])
            mark = scan["prices"][symbol]
            if (not _observed(scan) or not stamp or stamp.astimezone(EASTERN).date() != when.date()
                    or not entry_report_known(dict(scan, asof=stamp), when, max_age_seconds=600)
                    or not _finite(mark) or mark <= 0):
                return unknown
            stamps.append(stamp)
            values.append(mark)
        if values[-1] != price:
            return unknown
        gaps = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])]
        if not all(10 <= gap <= 120 for gap in gaps):
            return unknown
        moves = [sign * (b - a) / price * 100 for a, b in zip(values, values[1:])]
        old, new = (move * 60 / gap for move, gap in zip(moves, gaps))
        acceleration = new - old
        if not isfinite(acceleration):
            return unknown
        quiet = signal_features.QUIET_PCT
        change = acceleration * min(gaps) / 60
        if moves[1] <= -quiet:
            flow = "reversing"
        elif moves[1] < quiet:
            flow = "stalling"
        elif moves[0] >= quiet and change >= quiet:
            flow = "accelerating"
        elif change <= -quiet:
            flow = "slowing"
        else:
            flow = "steady"
        return flow, acceleration
    except _INVALID:
        return unknown


def _measure(tier, when, context, symbol, side, price, low, high, span, remaining, change):
    if (side not in SIDES or not isinstance(symbol, str) or not symbol.strip()
            or not all(map(_finite, (price, low, high))) or not 0 < low <= price <= high):
        return _unknown(tier)
    result = _unknown(tier, "unmeasured_range")
    sign = 1 if side == "long" else -1
    target = result["target_pct"]
    used = (price - low if sign > 0 else high - price) / price * 100
    target_price = price * (1 + sign * TARGET[tier])
    stop_price = price * (1 - sign * STOP[tier])
    if not all(isfinite(x) for x in (used, target_price, stop_price)):
        return _unknown(tier)
    flow, acceleration = _flow(context, symbol, price, sign, when)
    aligned = sign * change if _finite(change) else None
    result.update(target_price=target_price, stop_price=stop_price, target_distance_pct=target,
                  used_pct=used, required_range_pct=used + target, directional_change_pct=aligned,
                  flow=flow, acceleration=acceleration)
    if not (_finite(span) and span >= 0 and _finite(remaining) and 0 <= remaining < 1):
        return result
    # Invert the same room/(room+target) used by live and historical
    # challengers. This retains the clock and matched-volume discounts.
    room = target * remaining / (1 - remaining)
    shortfall = max(0., target - room)
    reasons = []
    if shortfall:
        reasons.append("below_target_room")
    exhausted = used >= span
    if exhausted:
        reasons.append("range_consumed")
    extended = used >= target and aligned is not None and aligned >= target
    if extended:
        reasons.append("extended_from_both_anchors")
    confirmed = flow == "accelerating"
    if confirmed:
        reasons.append("confirmed_acceleration")
    # Exhaustion requires actual distance traveled. Zero matched activity,
    # a quiet tape, or zero remaining on its own never redirects a candidate.
    defer = tier == "main" and exhausted and extended and not confirmed
    multiplier = 1. if confirmed else 1. - MAX_DISCOUNT * (shortfall / target)
    result.update(status="defer" if defer else "pass", defer=defer, multiplier=multiplier,
                  reasons=reasons, range_pct=span, remaining=remaining,
                  remaining_pct=room, shortfall_pct=shortfall)
    return result


def main(snapshot, side, when, context=None):
    """Assess even a lone candidate against two observed directional moves."""
    try:
        local = source_time(when).astimezone(EASTERN)
        s = validate_reach(snapshot, local)
        if not reach_ready(s):
            return _unknown("main", "unmeasured_range")
        try:
            validate(s, local)
        except _INVALID:
            s = without_signals(s)
        change = s.change_percent
        if not _finite(change) or change <= -100:
            return _unknown("main")
        # Prefer the observed prior close. Older scans may retain only the
        # screener's change vs that close, which uses the same denominator.
        if _finite(s.previous_close) and s.previous_close > 0:
            change = (s.price - s.previous_close) / s.previous_close * 100
        inputs = signal_features.main(s, side)
        return _measure("main", local, context, s.symbol, side, s.price, s.day_low, s.day_high,
                        min(s.prior_session_range, s.premarket_range), inputs["remaining"], change)
    except _INVALID:
        return _unknown("main")


def fallback_raw(row, when, context=None):
    """Use the saved nomination fields. Mandatory participation always remains eligible."""
    try:
        local = source_time(when).astimezone(EASTERN)
        session = get_trading_session(local.date())
        if not session or not session.market_open <= local < session.exit_time:
            return _unknown("fallback", "outside_session")
        evidence = row["evidence"]
        if not _observed(row) or not _observed(evidence):
            return _unknown("fallback")
        drift = evidence.get("from_open")
        inputs = signal_features.fallback_raw(row, local)
        return _measure("fallback", local, context, row["symbol"], row["side"],
                        row["signal_price"], row["signal_low"], row["signal_high"],
                        evidence.get("prior_session_range"), inputs["remaining"],
                        100 * drift if _finite(drift) and drift > -1 else None)
    except _INVALID:
        return _unknown("fallback")


def fallback(pick, when, context=None):
    """Project the live pick onto exactly the sidecar inputs. Scores and outcomes are excluded."""
    try:
        s = pick.snapshot
        row = dict(symbol=s.symbol, side=pick.side, evidence=pick.evidence,
                   signal_price=s.price, signal_low=s.day_low, signal_high=s.day_high)
        return fallback_raw(row, when, context)
    except _INVALID:
        return _unknown("fallback")
