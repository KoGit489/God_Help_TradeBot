"""Fixed research-only opening detectors. Inputs must stop at the opening bell."""

from __future__ import annotations

from datetime import datetime
from math import isfinite, sqrt
from statistics import median
from typing import NamedTuple

from .finalist_models import activity_discount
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
ADDITIONAL = {"long": ("breakout", "turnover_expansion"), "short": ("breakdown", "turnover_contraction")}
SETUPS = {side: (*names, *ADDITIONAL[side]) for side, names in SPECIALISTS.items()}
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
    """The supplied cutoff may precede the bell. Only completed positive-volume bars count."""
    end = int(bell.timestamp())
    start = int(bell.replace(hour=4, minute=0).timestamp())
    expected = (end - start) // 300
    rows = {t: row for t, row in prints.items() if start <= t <= end - 300 and t % 300 == 0 and row[4] > 0}
    if end - 300 not in rows:
        return {}
    last = rows[end-300][3]
    high, low = max(r[1] for r in rows.values()), min(r[2] for r in rows.values())
    result = {
        "premarket_volume": sum(r[4] for r in rows.values()),
        "premarket_range": (high / low - 1) * 100,
        "premarket_print_fraction": len(rows) / expected,
    }
    if previous_close:
        result["gap"] = (last / previous_close - 1) * 100
    if prior is not None:
        result["prior_session_range"] = prior
    if high > low:
        result["premarket_location"] = (last - low) / (high - low)
    if len(rows) == expected:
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


def interval_volumes(prints: dict[float, Print], cutoff: datetime) -> dict[int, float]:
    """Complete, clock-aligned five-minute intervals ending at the same local time each day."""
    end = int(cutoff.timestamp())
    totals, volume = {}, 0.
    for minutes in range(5, WINDOWS[-1] + 1, 5):
        row = prints.get(end - minutes * 60)
        if row is None or row[4] <= 0:
            break
        volume += row[4]
        if minutes in WINDOWS:
            totals[minutes] = volume
    return totals


def matched_volume(current, history, minimum: int = 3) -> tuple[int, int, float] | None:
    """Prefer the longest observable window, independently of the ratio or any later move."""
    for minutes in reversed(WINDOWS):
        if minutes not in current:
            continue
        previous = [day[minutes] for day in history if minutes in day]
        if len(previous) >= minimum:
            return minutes, len(previous), current[minutes] / median(previous)
    return None


def context(prints: dict[float, Print], cutoff: datetime) -> dict[str, float]:
    """Comparisons from adjacent complete windows. No fabricated zeros for missing bars."""
    end = int(cutoff.timestamp())
    result = {}
    stamps = range(end - 1800, end, 300)
    if not all(t in prints and prints[t][4] > 0 for t in stamps):
        return result
    bars = [prints[t] for t in stamps]
    first, last = bars[:3], bars[3:]

    def dollar_volume(block):
        return sum((h+l+c)/3*v for _, h, l, c, v in block)

    def width(block):
        return max(r[1] for r in block) - min(r[2] for r in block)

    result["volume_share"] = sum(r[4] for r in last) / sum(r[4] for r in bars)
    result["turnover_share"] = dollar_volume(last) / dollar_volume(bars)
    if width(first) + width(last):
        result["range_share"] = width(last) / (width(first) + width(last))
    # Require the close to break a pre-existing range, not just an intrabar wick.
    result["break"] = (1 if bars[-1][3] > max(r[1] for r in bars[:-1]) else
                       -1 if bars[-1][3] < min(r[2] for r in bars[:-1]) else 0)
    # Independent bearish hypotheses. The first 15 minutes set the reference
    # levels, the second 15 minutes have to demonstrate failure or acceptance.
    resistance = max(r[1] for r in first)
    support = min(r[2] for r in first)
    result["failed_high"] = float(max(r[1] for r in last) > resistance
                                  and last[-1][3] < min(resistance, first[-1][3]))
    result["below_support"] = float(last[-1][3] < last[-2][3] < support)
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
    return Read(model, _score(values, side, quiet=model == quiet))


def _score(values: dict[str, float], side: str, *, quiet: bool = False) -> float:
    sign = 1 if side == "long" else -1

    # Median across horizons, then an equal-weight vote per family. The remaining
    # indicators are measured for coverage/redundancy auditing, never searched for
    # a best-fitting set of thresholds. Missing inputs earn no votes.
    def aligned(name: str, center: float = 0, direction: int = sign) -> bool:
        readings = [values[k] for w in WINDOWS if (k := f"{name}_{w}m") in values]
        return bool(readings) and direction * (median(readings) - center) > 0

    trend = (aligned("efficiency"), aligned("above_mean"), aligned("return"))
    pressure = (aligned("signed_volume"), aligned("money_flow"), aligned("body_balance"))
    activity = (aligned("volume_lift", 1, 1), aligned("volume_trend", 0, 1),
                values.get("same_time_volume_ratio", values.get("matched_interval_volume_ratio", 0)) > 1)
    structure = (aligned("vs_vwap"), aligned("location", .5),
                 aligned("range_expansion", 1, -1 if quiet else 1))
    return sum(sum(votes) / len(votes) for votes in (trend, pressure, activity, structure)) / 4


def nominees(values: dict[str, float], side: str, config: BotConfig) -> list[Read]:
    """A ticker may qualify for several setups. Turnover is observed volume, never book depth."""
    base = detect(values, side, config)
    results = [base] if base else []
    sign = 1 if side == "long" else -1
    if (values.get("premarket_volume", 0) < config.min_average_volume
            or sign * values.get("return_15m", 0) <= 0 or sign * values.get("signed_volume_15m", 0) <= 0):
        return results
    breakout, turnover = ADDITIONAL[side]
    if values.get("break") == sign and values.get("volume_share", 0) > .5:
        results.append(Read(breakout, _score(values, side)))
    if sign * (values.get("turnover_share", .5) - .5) > 0:
        results.append(Read(turnover, _score(values, side)))
    return results


def movement_potential(values: dict[str, float], config: BotConfig) -> tuple[float | None, str]:
    """Direction-free ranking, fixed before the open. This score is not a probability."""
    if values.get("premarket_volume", 0) < config.min_average_volume:
        return None, "low_observed_volume"
    # No stale features or substitutions across gaps in the latest 15 minutes.
    if "range_15m" not in values or "premarket_range" not in values:
        return None, "missing_recent_range"
    intensity = next((values[k] for k in ("same_time_volume_ratio", "matched_interval_volume_ratio",
                                           "volume_lift_15m") if k in values), None)
    if intensity is None:
        return None, "missing_activity"
    history = values.get("prior_session_range")
    current, recent = values["premarket_range"] / 100, values["range_15m"]
    if any(not isfinite(v) or v < 0 for v in (current, recent, intensity, history or 0)):
        return None, "invalid_input"
    # x / (x + reference) bounds outliers. Fixed anchors are the existing
    # target and stop distances, and parity with observed comparison volume.
    broad = current / (current + config.target_pct)
    if history is not None:
        broad = (broad + history / (history + config.target_pct * 100)) / 2
    score = (broad + recent / (recent + config.stop_pct) + intensity / (1 + intensity)) / 3
    source = ("full" if "same_time_volume_ratio" in values else
              "matched" if "matched_interval_volume_ratio" in values else "recent")
    return score, source


def alternate_setups(values: dict[str, float], config: BotConfig) -> list[Read]:
    """Separate from the incumbent competition. All inputs are completed premarket bars."""
    if values.get("premarket_volume", 0) < config.min_average_volume:
        return []
    result = []
    if "prior_session_range" not in values or "gap" not in values:
        # No guessed prior close or normal volume. Demand agreement on the
        # current tape and acceleration from its own first to last M5 bar.
        for side, sign in (("long", 1), ("short", -1)):
            if (values.get("volume_lift_15m", 0) > 1 and
                    all(sign * values.get(key, 0) > 0 for key in
                        ("return_15m", "signed_volume_15m", "vs_vwap_15m"))):
                result.append(Read("sparse_" + side, _score(values, side)))
    # Exhaustion can occur on an up gap. A sustained support break needs
    # expanding turnover but no gap, prior close or bullish mirror signal.
    if values.get("money_flow_15m", 0) < 0 and values.get("vs_vwap_15m", 0) < 0:
        if values.get("failed_high") == 1 and values.get("gap", 0) > 0:
            result.append(Read("short_exhaustion", _score(values, "short")))
        if values.get("below_support") == 1 and values.get("turnover_share", 0) > .5:
            result.append(Read("short_support_break", _score(values, "short")))
    return result


# Keep the additional short hypotheses out of SETUPS and alternate_setups.
# Those feed the existing, prospectively locked comparison.
BEARISH = ("failed_breakout", "lower_highs", "vwap_rejection", "support_break",
           "selling_acceleration", "gap_exhaustion", "failed_recovery", "relative_weakness")


def bearish_evidence(prints: dict[float, Print], cutoff: datetime, previous_close: float | None,
                     market_15m: float | None) -> dict[str, bool]:
    """Independent pre-open hypotheses. Absent means the test was unavailable, not a negative vote."""
    end = int(cutoff.timestamp())

    def window(stop):
        stamps = range(stop - 900, stop, 300)
        if all(t in prints and prints[t][4] > 0 for t in stamps):
            return [prints[t] for t in stamps]
        return []

    last = window(end)
    if not last:
        return {}
    a, b, c = last
    result = {
        "lower_highs": a[1] > b[1] > c[1] and c[3] < a[3],
        # A bounce between the selloff and the new low must close in a distinct bar.
        "failed_recovery": a[3] < b[3] < a[0] and c[3] < a[3],
    }
    if market_15m is not None and isfinite(market_15m):
        result["relative_weakness"] = c[3] / a[0] - 1 < min(market_15m, 0.)
    if previous_close is not None and isfinite(previous_close) and previous_close > 0:
        # The premium over the prior close contracts during the last 15 minutes.
        result["gap_exhaustion"] = a[0] > previous_close and c[3] < b[3] < a[0]
    first = window(end - 900)
    if not first:
        return result
    resistance = max(bar[1] for bar in first)
    support = min(bar[2] for bar in first)
    # Use a completed reference window. The rejection candle cannot move its own VWAP.
    vwap = sum((h + l + close) / 3 * v for _, h, l, close, v in first) / sum(r[4] for r in first)

    def down_volume(rows):
        # Down-candle volume is a proxy. M5 prints do not establish aggressor side.
        return sum(v for opening, _, _, close, v in rows if close < opening)

    result.update(
        failed_breakout=max(a[1], b[1]) > resistance and c[3] < min(resistance, first[-1][3]),
        vwap_rejection=c[3] < b[3] < vwap <= c[1],
        support_break=c[3] < b[3] < support,
        selling_acceleration=down_volume(last) > down_volume(first) and c[3] < a[0],
    )
    return result


def bearish_strength(values: dict[str, float]) -> float:
    """Use the same fixed family vote for all new shorts. Overlapping tests confer no bonus."""
    return _score(values, "short")


def finalist_inputs(prints: dict[float, Print], cutoff: datetime, values: dict[str, float],
                    config: BotConfig) -> dict[str, dict[str, float | None]]:
    """Bounded M5 proxies, signed before any regular-session prices are read."""
    end = int(cutoff.timestamp())
    stamps = range(end - 900, end, 300)
    if not all(t in prints and prints[t][4] > 0 for t in stamps):
        return {}
    bars = [prints[t] for t in stamps]
    high, low = max(r[1] for r in bars), min(r[2] for r in bars)
    price = bars[-1][3]
    prior = values.get("prior_session_range")
    result = {}
    for side, sign in (("long", 1), ("short", -1)):
        distance = price - low if sign == 1 else high - price
        remaining = None
        if prior is not None:
            unused = max(0., prior / 100 - distance / price)
            ratio = values.get("same_time_volume_ratio", values.get("matched_interval_volume_ratio"))
            unused *= activity_discount(ratio)
            remaining = unused / (unused + config.target_pct)
        # A high and a low in the same bar have no known order. Anchor adverse
        # excursions only to an earlier completed close or the initial open.
        reference = previous = bars[0][0]
        adverse = 0.
        advances = 0
        for _, top, bottom, close, _ in bars:
            extreme = bottom if sign == 1 else top
            adverse = max(adverse, sign * (1 - extreme / reference))
            if sign * (close - reference) > 0:
                reference = close
            advances += sign * (close - previous) > 0
            previous = close
        signed = values.get("signed_volume_15m")
        persistence = None if signed is None else (advances / len(bars) + (1 + sign * signed) / 2) / 2
        vwap = values.get("vs_vwap_15m")
        retention = None
        if high > low and vwap is not None:
            relative = sign * vwap
            vwap_score = .5 + .5 * relative / (abs(relative) + config.stop_pct)
            retention = (distance / (high - low) + vwap_score) / 2
        result[side] = dict(remaining=remaining, safety=1 / (1 + adverse / config.stop_pct),
                            persistence=persistence, retention=retention)
    return result
