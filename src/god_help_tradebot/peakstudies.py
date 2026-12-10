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
from .peakbars import bar_candidates

STUDY_RULES = "peak-families-v2"
PREVIOUS_RULES = "peak-context-ema921-v1"
FAMILIES: dict[str, tuple[str, ...]] = {
    "structure": ("structure_failure", "vertical_stall"),
    "momentum": ("ema_9_21", "macd", "ema50", "multiframe"),
    "participation": ("distribution", "mfi_divergence", "obv_divergence", "ad_divergence", "tape_activity"),
    "levels": ("vwap_extension", "anchored_vwap", "prior_levels", "opening_range", "gap_rejection", "volume_zone"),
    "liquidity": ("trade_tape", "persistent_tape", "liquidity", "large_prints", "displayed_refill"),
    "regime": ("volatility", "range_regime", "band_rejection", "regime", "time_of_day"),
    "market": ("market_breadth", "sector_strength", "peer_divergence", "benchmark_regime"),
    "options_events": ("options_positioning", "iv_change", "scheduled_release"),
}
STUDIES = tuple(name for group in FAMILIES.values() for name in group)
SOURCE_TTL = {"market_breadth": 90, "sector_strength": 90, "prior_levels": 86400,
              "trade_tape": 60, "options_positioning": 600, "time_of_day": 86400, "iv_change": 600,
              "tape_activity": 60, "volume_zone": 60, "large_prints": 60, "displayed_refill": 60,
              "peer_divergence": 90, "benchmark_regime": 90, "persistent_tape": 60, "scheduled_release": 21600}
WIDTHS = {"prior_levels": 3, "options_positioning": 2, "time_of_day": 4, "tape_activity": 2,
          "large_prints": 2, "displayed_refill": 2, "peer_divergence": 2, "benchmark_regime": 3,
          "persistent_tape": 2}


@dataclass(frozen=True)
class StudyReading:
    signals: dict[str, float] = field(default_factory=lambda: dict[str, float]())
    values: dict[str, float] = field(default_factory=lambda: dict[str, float]())
    missing: tuple[str, ...] = STUDIES
    points: float = 0.0

    def summary(self) -> str:
        scores = " ".join(f"{key}={value:.2f}" for key, value in self.signals.items())
        values = " ".join(f"{key}={value:.4f}" for key, value in self.values.items())
        return f"studies={self.points:+.2f} rules={STUDY_RULES} {scores}; {values}; unavailable={','.join(self.missing) or 'none'}"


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
        width = WIDTHS.get(name, 1)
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
        if name in ("tape_activity", "large_prints", "displayed_refill") and min(values) < 0:
            continue
        if name == "volume_zone" and values[0] <= 0:
            continue
        if name == "persistent_tape" and not all(0 <= v <= 1 for v in values):
            continue
        if name == "scheduled_release" and values[0] < now:
            continue
        if name == "benchmark_regime" and not (values[0] >= 0 and all(abs(v) <= 1 for v in values[1:])):
            continue
        kept[name] = {"asof": row["asof"], "values": list(values)}
    return kept


def valid_bar(row: Any, stamp: float, *, unknown_volume: bool = False) -> bool:
    return (is_array(row) and len(row) == 6 and type(row[0]) is int and 0 <= row[0] and (row[0] + 1) * 60 <= stamp
            and all(finite(v) for v in row[1:5])
            and 0 < row[3] <= min(row[1], row[4]) <= max(row[1], row[4]) <= row[2]
            and ((unknown_volume and row[5] is None) or (finite(row[5]) and row[5] >= 0)))


def clean_peak_input(raw: Any, now: float) -> dict[str, Any] | None:
    """Validate recorded evidence without admitting future bars or incompatible detector versions."""
    if not is_object(raw) or raw.get("rules") not in (STUDY_RULES, PREVIOUS_RULES):
        return None
    stamp = raw.get("asof")
    if not finite(stamp) or not 0 <= now - stamp <= 90:
        return None
    news = raw.get("news", {})
    if (not is_object(news) or news.get("direction") not in ("long", "short")
            or not finite(news.get("pressure")) or not -1 <= news["pressure"] <= 1
            or not finite(news.get("freshness")) or not 0 <= news["freshness"] <= 1):
        return None
    result: dict[str, Any] = {"rules": raw["rules"], "asof": stamp, "context": clean_context(raw.get("context"), stamp),
              "news": {key: news[key] for key in ("direction", "pressure", "freshness")}}
    if "bars" in raw:
        bars = raw["bars"]
        if not is_array(bars) or len(bars) > 400:
            return None
        previous = -1
        for bar in bars:
            if not valid_bar(bar, stamp) or bar[0] <= previous:
                return None
            previous = bar[0]
        result["bars"] = bars
    return result


def study_peak(*, direction: str, price: float, extreme: float, bars: Sequence[PeakBar],
               book: Sequence[BookSample] = (), session_start_minute: int | None = None,
               context: Mapping[str, Any] | None = None, now: float | None = None,
               vwap: float | None = None) -> StudyReading:
    """Eight bounded families, using only evidence available at this decision."""
    side = 1 if direction == "long" else -1
    signals: dict[str, float] = {}
    values: dict[str, float] = {}
    if not all(finite(v) and v > 0 for v in (price, extreme)):
        return StudyReading()
    completed = list(bars) if now is None else [b for b in bars if (b.minute + 1) * 60 <= now]
    if any(not all(finite(v) for v in (b.open, b.high, b.low, b.close, b.volume)) or
           not 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high or b.volume < 0 for b in completed):
        return StudyReading()
    if any(a.minute >= b.minute for a, b in zip(completed, completed[1:])):
        return StudyReading()
    if completed and now is not None and now - (completed[-1].minute + 1) * 60 > 90:
        completed = []
    recent = completed[-60:]
    atr = _atr(recent)
    noise = max(atr or price * 0.001, price * 0.0001)
    pullback = max(0.0, side * (extreme - price))
    context = clean_context(dict(context or {}), now) if now is not None else {}
    retreat = _clamp(pullback / noise)
    if atr is not None:
        bar_candidates(recent, side, price, extreme, noise, signals, values)
        values["giveback_atr"] = pullback / atr

    if len(recent) >= 21:
        closes = [side * b.close for b in recent]
        fast, slow = _ema_series(closes, 9), _ema_series(closes, 21)
        spread = fast[-1] - slow[-1]
        lost_fast = closes[-1] < fast[-1] and closes[-2] < fast[-2]
        lost_slow = closes[-1] < slow[-1] and closes[-2] < slow[-2]
        crossed = fast[-1] < slow[-1] and fast[-3] >= slow[-3]
        falling = fast[-1] < fast[-3] and slow[-1] < slow[-3]
        signals["ema_9_21"] = 0.2 * lost_fast + 0.2 * lost_slow + 0.4 * crossed + 0.2 * falling
        values.update(ema9=side * fast[-1], ema21=side * slow[-1], ema_spread_atr=spread / noise,
                      ema9_slope_atr=(fast[-1] - fast[-3]) / noise, ema21_slope_atr=(slow[-1] - slow[-3]) / noise)

    session = [b for b in completed if session_start_minute is not None and b.minute >= session_start_minute]
    # Do not silently replace a full-session study with a rolling-window approximation.
    stride = min((b.minute - a.minute for a, b in zip(session, session[1:])), default=1)
    if (session_start_minute is not None and session and stride in (1, 5)
            and session[0].minute == session_start_minute + stride - 1):
        average = vwap if vwap is not None else vwap_since(session, session_start_minute)
        if (average is not None and average > 0 and atr is not None and all(b.volume > 0 for b in session)
                and len(session) * stride == session[-1].minute - session_start_minute + 1):
            extension = side * (extreme - average) / noise
            signals["vwap_extension"] = _clamp((extension - 2) / 3) * _clamp(pullback / noise)
            values["vwap_extension_atr"] = extension
        opening = [b for b in session if b.minute < session_start_minute + 15]
        if len(opening) == 15 // stride and session[-1].minute >= session_start_minute + 15:
            level = max(b.high for b in opening) if side == 1 else min(b.low for b in opening)
            signals["opening_range"] = (min(1.0, pullback / noise)
                                        if side * (extreme - level) > 0 and side * (price - level) < 0 else 0.0)
            values["opening_level"] = level
        if "prior_levels" in context:
            opened = session[0].open
            prior_close = context["prior_levels"]["values"][2]
            gap = side * (opened - prior_close)
            signals["gap_rejection"] = _clamp(gap / max(2 * noise, prior_close * 0.02) - 1) * _clamp(side * (opened - price) / noise)
            values["opening_gap_pct"] = (opened / prior_close - 1) * 100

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
        elif name == "persistent_tape":
            a, b = [side * (0.5 - share) * 2 for share in data]
            signals[name] = min((a, b), key=abs) if a * b > 0 else 0.0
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
        elif name == "tape_activity":
            frequency, size = data
            signals[name] = _clamp(1 - min(frequency, size)) * retreat
            values.update(print_rate_ratio=frequency, print_size_ratio=size)
        elif name in ("large_prints", "displayed_refill"):
            # [buy, sell] prints; [bid, ask] displayed refills.
            adverse, supporting = (data[1], data[0]) if side == 1 else (data[0], data[1])
            signals[name] = _clamp((adverse - supporting) / 3, -1, 1) if max(data) >= 2 else 0.0
        elif name == "volume_zone":
            level = data[0]
            signals[name] = _clamp(1 - abs(extreme - level) / (2 * noise)) * _clamp(side * (level - price) / noise)
            values["volume_zone_price"] = level
        elif name == "peer_divergence":
            held, peer = (side * v for v in data)
            signals[name] = _clamp(held / 0.5) * _clamp(-peer / 0.25)
            values["peer_return_pct"] = side * peer
        elif name == "benchmark_regime":
            ratio, before, after = data
            signals[name] = max(_clamp(ratio - 1.5), _clamp(before - after)) * retreat
            values.update(benchmark_vol_ratio=ratio, correlation_change=after - before)
        elif name == "iv_change":
            # IV carries no return direction; only corroborate an observed pullback.
            signals[name] = _clamp(abs(data[0]) / 0.10) * retreat
            values["matched_iv_change"] = data[0]
        elif name == "scheduled_release" and now is not None:
            minutes = (data[0] - now) / 60
            signals[name] = 0.5 * _clamp(1 - minutes / 30) * retreat
            values["minutes_to_bls_release"] = minutes
    group_values: list[float] = []
    for group in FAMILIES.values():
        observed = [signals[key] for key in group if key in signals]
        group_values.append(max(observed, key=abs) if observed else 0.0)
    pressure = sum(group_values) / len(FAMILIES)
    points = pressure * (8.0 if pressure >= 0 else 4.0)
    return StudyReading(signals, values, tuple(key for key in STUDIES if key not in signals), points)
