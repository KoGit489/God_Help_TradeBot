"""Decision-time fallback diagnostics. No future bars, fills, ranks or outcomes are inputs."""
from __future__ import annotations

from math import isfinite, sqrt

from .execution_evidence import source_time
from .finalist_models import activity_discount
from .fallback_objective import STOP, TARGET
from .screen import FALLBACK_MIN_VOLUME

# Refresh the optional inputs without moving the sealed validation epoch.
FEATURE_RULES = "fallback-contender-features-v2"
FIELDS = ("remaining", "safety", "persistence", "retention")


def _number(value):
    try:
        return float(value) if type(value) in (float, int) and isfinite(value) else None
    except OverflowError:
        return None


def _support(x, reference):
    return 1. - reference / (x + reference)


def _aligned(x):
    return min(1., max(0., (1 + x) / 2))


def _bar_adverse(prefix, long):
    """The last 15 minutes. Do not assume the order of a single bar's high and low."""
    bars = prefix[-3:]
    peak = trough = bars[0][0]
    adverse = 0.
    for opening, high, low, close, _ in bars:
        if long:
            adverse = max(adverse, 1 - low / max(peak, opening), 1 - close / high)
        else:
            adverse = max(adverse, high / min(trough, opening) - 1, close / low - 1)
        peak, trough = max(peak, high), min(trough, low)
    return adverse


def features(side, evidence, when, session, *, price, low, high, volume, spread_pct=None, prefix=None, seed=None):
    """Four bounded comparisons shared by historical bars and independently recorded scans.

    Missing observations stay missing. Session range is a scale, never a target
    probability. No historical spread or depth is inferred from a closing mark.
    """
    result = dict.fromkeys(FIELDS)
    long = side == "long"
    sign = 1 if long else -1
    active = evidence.get("active") is True
    price, low, high, volume, spread_pct = map(_number, (price, low, high, volume, spread_pct))

    def read(key):
        return _number(evidence.get(key))

    # Older sidecars retained the exact change and previous price, but not
    # the session high/low. Never replace the latter with a 15-minute range.
    if price is None and active and read("previous") is not None and read("last_move") is not None:
        price = read("previous") + read("last_move")
    known_price = price is not None and price > 0
    prior = read("prior_session_range")
    if prior is None and isinstance(seed, dict):
        observed = source_time(seed.get("observed_at"))
        if observed and session.market_open <= observed < when:
            prior = _number(seed.get("prior_session_range"))
    if (known_price and prior is not None and prior >= 0 and high is not None and low is not None
            and 0 < low <= price <= high and high > low):
        # Subtract the move already used from a typical prior day's range.
        # Discount the residual by the actual clock, including shortened sessions.
        used = (price - low if long else high - price) / price
        fraction = (session.exit_time - when) / (session.exit_time - session.market_open)
        scale = sqrt(max(0., fraction)) * activity_discount(read("matched_volume"))
        result["remaining"] = _support(max(0., prior / 100 - used) * scale, TARGET)

    if not active:
        return result
    adverse = _bar_adverse(prefix, long) if prefix else read("long_drawdown" if long else "short_drawdown")
    if adverse is not None and adverse >= 0:
        risk = adverse
        if spread_pct is not None and spread_pct >= 0:
            risk += spread_pct / 100
        survival = STOP / (STOP + risk)
        if known_price and volume is not None and volume > 0:
            # Same turnover scale used by the fallback screen. This is a
            # liquidity proxy, not proof of displayed depth or a fill.
            survival *= _support(price * volume, FALLBACK_MIN_VOLUME * 10)
        result["safety"] = survival

    # Price efficiency, volume direction and benchmark strength are signed.
    # Compare volume to earlier intervals and prior days at this same clock.
    flow = [_aligned(sign * x) for x in (read("trend"), read("signed_activity"))
            if x is not None and abs(x) <= 1]
    if flow:
        for key in ("volume_pulse", "matched_volume"):
            ratio = read(key)
            if ratio is not None and ratio >= 0:
                flow.append(_support(ratio, 1.))
        strength = read("market_strength")
        if strength is not None:
            flow.append(_aligned(sign * strength / (100 * STOP)))
        result["persistence"] = sum(flow) / len(flow)

    # A failed push slips away from the favorable end of the recent range.
    # Reward holding VWAP and the opening break, with diminishing credit
    # for an impulse already extended away from volume-weighted support.
    bottom, top = read("sampled_low"), read("sampled_high")
    if known_price and bottom is not None and top is not None and 0 < bottom <= price <= top and top > bottom:
        hold = [(price - bottom if long else top - price) / (top - bottom)]
        vwap, edge = read("interval_vwap_proxy"), read("opening_high" if long else "opening_low")
        for reference in (vwap, edge):
            if reference and reference > 0:
                hold.append(_aligned(sign * (price - reference) / (price * STOP)))
        extension = max(0., sign * (price - vwap) / price) if vwap and vwap > 0 else 0.
        result["retention"] = sum(hold) / len(hold) * TARGET / (TARGET + extension)
    return result
