"""Fixed research-only opening detectors. Inputs must stop at the opening bell."""

from __future__ import annotations

from datetime import datetime
from math import isfinite, sqrt
from statistics import median
from typing import NamedTuple

from .config import BotConfig
from .screen import (
    FADE_MAX_RANGE_POSITION, FADE_MIN_CHANGE_PERCENT, PREPOP_MAX_CHANGE_PERCENT, PREPOP_MAX_RANGE_POSITION,
    PREPOP_MIN_CHANGE_PERCENT,
)

# One family gets at most one vote. Overlapping horizons are never independent confirmations.
WINDOWS = (15, 30, 60, 120)
FAMILIES = {
    "trend": ("return", "efficiency", "higher_highs", "higher_lows", "above_mean"),
    "pressure": ("signed_volume", "money_flow", "body_balance", "upper_wick", "lower_wick"),
    "activity": ("volume_lift", "volume_concentration", "dollar_volume", "impact", "volume_trend"),
    "structure": ("location", "range", "rms_return", "range_expansion", "vs_vwap"),
}
CONTEXT = ("gap", "premarket_volume", "premarket_location", "premarket_range", "prior_session_range",
           "same_time_volume_ratio", "premarket_print_fraction", "relative_strength")
FIELDS = (*CONTEXT, *(f"{name}_{window}m" for window in WINDOWS for group in FAMILIES.values() for name in group))
SPECIALISTS = {"long": ("prepop", "up_continuation", "rebound"), "short": ("predrop", "down_continuation", "fade")}
Print = tuple[float, float, float, float, float]


class Read(NamedTuple):
    model: str
    score: float


def _window(rows: list[Print]) -> dict[str, float]:
    """OHLCV features in decimal return units. Undefined ratios stay absent."""
    n = len(rows)
    opening, last = rows[0][0], rows[-1][3]
    top, bottom = max(r[1] for r in rows), min(r[2] for r in rows)
    span = top - bottom
    amount = sum(v for _, _, _, _, v in rows)
    turnover = sum((h + l + c) / 3 * v for _, h, l, c, v in rows)
    previous = [opening] + [r[3] for r in rows[:-1]]
    distance = sum(abs(r[3] - p) for r, p in zip(rows, previous))
    moves = [r[3] / p - 1 for r, p in zip(rows, previous)]
    widths = [h - l for _, h, l, _, _ in rows]
    half = n // 2
    trend = sum((i - (n-1)/2) * r[4] for i, r in enumerate(rows)) / (amount * (n-1)/2)
    result = {
        "return": last / opening - 1,
        "higher_highs": sum(b[1] > a[1] for a, b in zip(rows, rows[1:])) / (n-1),
        "higher_lows": sum(b[2] > a[2] for a, b in zip(rows, rows[1:])) / (n-1),
        "above_mean": last / (sum(r[3] for r in rows) / n) - 1,
        "signed_volume": sum(r[4] * ((r[3] > p) - (r[3] < p)) for r, p in zip(rows, previous)) / amount,
        "volume_lift": sum(r[4] for r in rows[-half:]) / sum(r[4] for r in rows[:half]),
        "volume_concentration": sum((r[4] / amount) ** 2 for r in rows),
        "dollar_volume": turnover,
        "impact": sum(abs(m) for m in moves) / turnover,
        "volume_trend": trend,
        "range": span / opening,
        "rms_return": sqrt(sum(m*m for m in moves) / n),
        "vs_vwap": last / (turnover / amount) - 1,
    }
    if distance:
        result["efficiency"] = (last - opening) / distance
    if span:
        result["location"] = (last - bottom) / span
    if sum(widths[:half]):
        result["range_expansion"] = sum(widths[-half:]) / sum(widths[:half])
    if total := sum(widths):
        result["upper_wick"] = sum(h - max(o, c) for o, h, _, c, _ in rows) / total
        result["lower_wick"] = sum(min(o, c) - l for o, _, l, c, _ in rows) / total
        result["body_balance"] = sum(c - o for o, _, _, c, _ in rows) / total
        result["money_flow"] = sum((2*c - h - l) / (h - l) * v for _, h, l, c, v in rows if h > l) / amount
    return result


def features(prints: dict[float, Print], bell: datetime, previous_close: float | None, prior: float | None,
             previous_volumes: list[float], market_return: float | None) -> dict[str, float]:
    """Use only completed positive-volume bars, never later gap fills or session extrema."""
    end = int(bell.timestamp())
    start = int(bell.replace(hour=4, minute=0).timestamp())
    rows = {t: row for t, row in prints.items() if start <= t <= end - 300 and t % 300 == 0 and row[4] > 0}
    if end - 300 not in rows:
        return {}
    last = rows[end-300][3]
    high, low = max(r[1] for r in rows.values()), min(r[2] for r in rows.values())
    result = {
        "premarket_volume": sum(r[4] for r in rows.values()),
        "premarket_range": (high / low - 1) * 100,
        "premarket_print_fraction": len(rows) / 66,
    }
    if previous_close:
        result["gap"] = (last / previous_close - 1) * 100
    if prior is not None:
        result["prior_session_range"] = prior
    if high > low:
        result["premarket_location"] = (last - low) / (high - low)
    if len(rows) == 66:
        if len(previous_volumes) >= 3:
            result["same_time_volume_ratio"] = result["premarket_volume"] / (sum(previous_volumes) / len(previous_volumes))
        if market_return is not None:
            result["relative_strength"] = last / rows[start][0] - 1 - market_return
    for minutes in WINDOWS:
        stamps = range(end - minutes * 60, end, 300)
        if not all(t in rows for t in stamps):
            break
        local = _window([rows[t] for t in stamps])
        result.update({f"{k}_{minutes}m": v for k, v in local.items() if isfinite(v)})
    return result


def detect(values: dict[str, float], side: str, config: BotConfig) -> Read | None:
    """Separate quiet accumulation/distribution, continuation and reversal on each side.

    These are prespecified price/volume hypotheses. Movement filters are evaluated
    separately so that runners lost to the existing range rule are observable.
    """
    required = ("gap", "premarket_location", "premarket_volume", "return_15m", "signed_volume_15m")
    if not all(k in values for k in required) or values["premarket_volume"] < config.min_average_volume:
        return None
    quiet, continuation, reversal = SPECIALISTS[side]
    sign = 1 if side == "long" else -1
    gap = sign * values["gap"]
    position = values["premarket_location"] if sign > 0 else 1 - values["premarket_location"]
    if PREPOP_MIN_CHANGE_PERCENT <= gap <= PREPOP_MAX_CHANGE_PERCENT and position <= PREPOP_MAX_RANGE_POSITION:
        model = quiet
    elif gap > PREPOP_MAX_CHANGE_PERCENT and position >= .75:
        model = continuation
    elif gap <= -FADE_MIN_CHANGE_PERCENT and position >= 1 - FADE_MAX_RANGE_POSITION:
        model = reversal
    else:
        return None
    if sign * values["signed_volume_15m"] <= 0 or sign * values["return_15m"] <= 0:
        return None

    # Median across horizons, then an equal-weight vote per family. The remaining
    # indicators are measured for coverage/redundancy auditing, never searched for
    # a best-fitting set of thresholds. Missing inputs earn no votes.
    def aligned(name: str, center: float = 0, direction: int = sign) -> bool:
        readings = [values[k] for w in WINDOWS if (k := f"{name}_{w}m") in values]
        return bool(readings) and direction * (median(readings) - center) > 0

    trend = (aligned("efficiency"), aligned("above_mean"), aligned("return"))
    pressure = (aligned("signed_volume"), aligned("money_flow"), aligned("body_balance"))
    activity = (aligned("volume_lift", 1, 1), aligned("volume_trend", 0, 1),
                values.get("same_time_volume_ratio", 0) > 1)
    structure = (aligned("vs_vwap"), aligned("location", .5),
                 aligned("range_expansion", 1, -1 if model == quiet else 1))
    return Read(model, sum(sum(votes) / len(votes) for votes in (trend, pressure, activity, structure)) / 4)
