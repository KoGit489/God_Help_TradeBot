"""Causal supplementary peak studies shared by the monitor and both replay engines.

Correlated studies share a group budget; they never add independent technical votes.
External observations expire using their source time, not the time a replay loaded them.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence, TypeGuard

# Share the detector's internal math instead of maintaining a second indicator implementation.
from .peak import BookSample, PeakBar, _atr, _clamp, _ema_series, _mean, vwap_since  # pyright: ignore[reportPrivateUsage]

STUDY_RULES = "peak-context-ema921-v1"
STUDIES = ("market_breadth", "sector_strength", "vwap_extension", "prior_levels", "opening_range",
           "trade_tape", "liquidity", "volatility", "options_positioning", "time_of_day", "ema_9_21")
SOURCE_TTL = {"market_breadth": 90, "sector_strength": 90, "prior_levels": 86400,
              "trade_tape": 60, "options_positioning": 600, "time_of_day": 86400}
GROUPS = (("market_breadth", "sector_strength"), ("vwap_extension", "prior_levels", "opening_range"),
          ("trade_tape", "liquidity"), ("volatility", "time_of_day"), ("options_positioning",), ("ema_9_21",))


@dataclass(frozen=True)
class StudyReading:
    signals: dict[str, float] = field(default_factory=lambda: dict[str, float]())
    values: dict[str, float] = field(default_factory=lambda: dict[str, float]())
    missing: tuple[str, ...] = STUDIES
    points: float = 0.0

    def summary(self) -> str:
        scores = " ".join(f"{key}={value:.2f}" for key, value in self.signals.items())
        values = " ".join(f"{key}={value:.4f}" for key, value in self.values.items())
        return f"studies={self.points:+.2f} {scores}; {values}; unavailable={','.join(self.missing) or 'none'}"


def finite(value: Any) -> TypeGuard[float | int]:
    return type(value) in (float, int) and math.isfinite(value)


def is_object(value: Any) -> TypeGuard[dict[Any, Any]]:
    return isinstance(value, dict)


def is_array(value: Any) -> TypeGuard[list[Any]]:
    return isinstance(value, list)


def clean_context(raw: Any, now: float) -> dict[str, dict[str, Any]]:
    """Only known, finite, source-dated observations; no guessed default values."""
    if not is_object(raw):
        return {}
    kept: dict[str, dict[str, Any]] = {}
    for name, ttl in SOURCE_TTL.items():
        row = raw.get(name)
        if not is_object(row) or not finite(row.get("asof")) or not 0 <= now - row["asof"] <= ttl:
            continue
        values = row.get("values")
        width = {"prior_levels": 3, "options_positioning": 2, "time_of_day": 4}.get(name, 1)
        if not is_array(values) or len(values) != width or not all(finite(value) for value in values):
            continue
        if name in ("market_breadth", "trade_tape") and not 0 <= values[0] <= 1:
            continue
        if name == "prior_levels" and not 0 < values[1] <= values[2] <= values[0]:
            continue
        if name == "options_positioning" and not (values[0] > 0 and 0 <= values[1] <= 1):
            continue
        if name == "time_of_day" and not (all(0 <= v <= 1 for v in values[:2])
                                          and all(v >= 10 and int(v) == v for v in values[2:])):
            continue
        kept[name] = {"asof": row["asof"], "values": list(values)}
    return kept


def clean_peak_input(raw: Any, now: float) -> dict[str, Any] | None:
    """Validate recorded evidence without admitting future bars or incompatible detector versions."""
    if not is_object(raw) or raw.get("rules") != STUDY_RULES:
        return None
    stamp = raw.get("asof")
    if not finite(stamp) or not 0 <= now - stamp <= 90:
        return None
    news = raw.get("news", {})
    if (not is_object(news) or news.get("direction") not in ("long", "short")
            or not finite(news.get("pressure")) or not -1 <= news["pressure"] <= 1
            or not finite(news.get("freshness")) or not 0 <= news["freshness"] <= 1):
        return None
    result: dict[str, Any] = {"rules": STUDY_RULES, "asof": stamp, "context": clean_context(raw.get("context"), stamp),
              "news": {key: news[key] for key in ("direction", "pressure", "freshness")}}
    if "bars" in raw:
        bars = raw["bars"]
        if not is_array(bars) or len(bars) > 400:
            return None
        previous = -1
        for bar in bars:
            if (not is_array(bar) or len(bar) != 6 or not all(finite(value) for value in bar)
                    or type(bar[0]) is not int or bar[0] <= previous or (bar[0] + 1) * 60 > stamp
                    or not 0 < bar[3] <= min(bar[1], bar[4]) <= max(bar[1], bar[4]) <= bar[2] or bar[5] < 0):
                return None
            previous = bar[0]
        result["bars"] = bars
    return result


def study_peak(*, direction: str, price: float, extreme: float, bars: Sequence[PeakBar],
               book: Sequence[BookSample] = (), session_start_minute: int | None = None,
               context: Mapping[str, Any] | None = None, now: float | None = None,
               vwap: float | None = None) -> StudyReading:
    """Eleven studies, direction mirrored, using only observations available at this decision."""
    side = 1 if direction == "long" else -1
    signals: dict[str, float] = {}
    values: dict[str, float] = {}
    if not all(finite(v) and v > 0 for v in (price, extreme)):
        return StudyReading()
    if any(not all(finite(v) for v in (b.open, b.high, b.low, b.close, b.volume)) or
           not 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high or b.volume < 0 for b in bars):
        return StudyReading()
    completed = list(bars) if now is None else [b for b in bars if (b.minute + 1) * 60 <= now]
    if any(a.minute >= b.minute for a, b in zip(completed, completed[1:])):
        return StudyReading()
    recent = completed[-60:]
    atr = _atr(recent)
    noise = max(atr or price * 0.001, price * 0.0001)
    pullback = max(0.0, side * (extreme - price))
    context = clean_context(dict(context or {}), now) if now is not None else {}

    if len(recent) >= 21:
        closes = [side * b.close for b in recent]
        fast, slow = _ema_series(closes, 9), _ema_series(closes, 21)
        spread = fast[-1] - slow[-1]
        lost = closes[-1] < fast[-1] and closes[-2] < fast[-2]
        crossed = fast[-1] < slow[-1] and fast[-3] >= slow[-3]
        falling = fast[-1] < fast[-3] and slow[-1] < slow[-3]
        signals["ema_9_21"] = min(1.0, 0.4 * lost + 0.4 * crossed + 0.2 * falling)
        values.update(ema9=side * fast[-1], ema21=side * slow[-1], ema_spread_atr=spread / noise)

    session = [b for b in completed if session_start_minute is not None and b.minute >= session_start_minute]
    # Do not silently replace a full-session study with a rolling-window approximation.
    stride = min((b.minute - a.minute for a, b in zip(session, session[1:])), default=1)
    if (session_start_minute is not None and session and stride in (1, 5)
            and session[0].minute == session_start_minute + stride - 1):
        average = vwap if vwap is not None else vwap_since(session, session_start_minute)
        if average is not None and average > 0 and atr is not None:
            extension = side * (extreme - average) / noise
            signals["vwap_extension"] = _clamp((extension - 2) / 3) * _clamp(pullback / noise)
            values["vwap_extension_atr"] = extension
        opening = [b for b in session if b.minute < session_start_minute + 15]
        if len(opening) == 15 // stride and session[-1].minute >= session_start_minute + 15:
            level = max(b.high for b in opening) if side == 1 else min(b.low for b in opening)
            signals["opening_range"] = (min(1.0, pullback / noise)
                                        if side * (extreme - level) > 0 and side * (price - level) < 0 else 0.0)
            values["opening_level"] = level

    if len(recent) >= 29 and atr is not None:
        prior = _atr(recent[:-14])
        if prior is not None:
            ratio = atr / prior
            signals["volatility"] = _clamp((ratio - 1.25) / 1.25) * _clamp(pullback / noise)
            values["atr_ratio"] = ratio
    samples = [b for b in book[-8:] if all(finite(v) for v in (b.bid, b.ask, b.bid_size, b.ask_size))
               and 0 < b.bid <= b.ask and b.bid_size > 0 and b.ask_size > 0]
    if len(samples) >= 4:
        spreads = [b.ask - b.bid for b in samples]
        depths = [(b.bid_size if side == 1 else b.ask_size) for b in samples]
        base_spread, base_depth = _mean(spreads[:-1]), _mean(depths[:-1])
        widening = _clamp((spreads[-1] / base_spread - 1) / 2) if base_spread > 0 else 0.0
        thinning = _clamp((1 - depths[-1] / base_depth) / 0.75)
        signals["liquidity"] = max(widening, thinning) * _clamp(pullback / noise)
        values["exit_depth_ratio"] = depths[-1] / base_depth

    for name, row in context.items():
        data = row["values"]
        if name == "market_breadth":
            signals[name] = _clamp(side * (0.5 - data[0]) * 2, -1, 1)
            values["advancing_sector_fraction"] = data[0]
        elif name == "sector_strength":
            signals[name] = _clamp(-side * data[0] / 0.5, -1, 1)
            values["sector_relative_percent"] = data[0]
        elif name == "trade_tape":
            signals[name] = _clamp(side * (0.5 - data[0]) * 2, -1, 1)
            values["tape_buy_share"] = data[0]
        elif name == "prior_levels":
            high, low, close = data
            levels = (high, close) if side == 1 else (low, close)
            signals[name] = max((_clamp(1 - abs(extreme - level) / (2 * noise)) *
                                 _clamp(side * (level - price) / noise) for level in levels), default=0.0)
        elif name == "options_positioning":
            strike, concentration = data
            # OI does not reveal dealers' inventory sign. This is a concentration/rejection study only.
            signals[name] = concentration * _clamp(1 - abs(extreme - strike) / (2 * noise)) * _clamp(pullback / noise)
            values.update(option_strike=strike, gamma_oi_concentration=concentration)
        elif name == "time_of_day":
            probability = data[0 if side == 1 else 1]
            signals[name] = _clamp((probability - 0.5) * 2, -1, 1) * _clamp(pullback / noise)
            values["historical_reversal_rate"] = probability
    group_values: list[float] = []
    for group in GROUPS:
        observed = [signals[key] for key in group if key in signals]
        group_values.append(max(observed, key=abs) if observed else 0.0)
    pressure = sum(group_values) / len(GROUPS)
    points = pressure * (8.0 if pressure >= 0 else 4.0)
    return StudyReading(signals, values, tuple(key for key in STUDIES if key not in signals), points)
