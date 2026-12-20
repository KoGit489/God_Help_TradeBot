"""Chart-pattern detection for intraday penny-stock momentum.

Analyzes recent OHLCV bars (1m/5m/15m) for the classic day-trade setups that fit
a single-day-hold strategy: bull flags, higher-low bases, high-of-day breakouts
with volume, and inverse head-and-shoulders bottoms (bearish mirrors include the
head-and-shoulders top). Each detector returns a 0-1 score; the best pattern wins.
Missing bar data degrades to neutral rather than failing the candidate.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable

from .broker import WebullSandboxBroker, US_STOCK_CATEGORY


@dataclass(frozen=True)
class Bar:
    time: str
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class PatternReport:
    symbol: str
    score: float
    pattern: str | None
    detail: str
    has_data: bool


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def bars_from_response(payload: Any) -> list[Bar]:
    """Extract bars from the SDK's nested {result: [{result: [...]}]} shape, oldest first."""
    if isinstance(payload, dict):
        outer = payload.get("result", payload.get("data", []))
    else:
        outer = payload
    if not isinstance(outer, list):
        return []

    bars: list[Bar] = []
    for series in outer:
        if not isinstance(series, dict):
            continue
        rows = series.get("result", series.get("data", []))
        if not isinstance(rows, list):
            continue
        for row in rows:
            if not isinstance(row, dict):
                continue
            bars.append(
                Bar(
                    time=str(row.get("time", "")),
                    open=_float(row.get("open")),
                    high=_float(row.get("high")),
                    low=_float(row.get("low")),
                    close=_float(row.get("close")),
                    volume=_float(row.get("volume")),
                )
            )
    # API returns newest first; reverse to chronological order.
    return list(reversed(bars))


def _avg(values: Iterable[float]) -> float:
    values = list(values)
    return sum(values) / len(values) if values else 0.0


def bull_flag_score(bars: list[Bar]) -> float:
    """Spike then tight consolidation on shrinking volume: the flag before continuation."""
    if len(bars) < 8:
        return 0.0
    recent = bars[-8:]
    spike = recent[:4]
    flag = recent[-4:]

    spike_move = (spike[-1].close - spike[0].open) / spike[0].open if spike[0].open else 0.0
    if spike_move < 0.02:
        return 0.0

    flag_range = max(b.high for b in flag) - min(b.low for b in flag)
    flag_mid = _avg([b.close for b in flag])
    tightness = 1 - min(flag_range / flag_mid / 0.03, 1.0) if flag_mid else 0.0

    spike_vol = _avg(b.volume for b in spike)
    flag_vol = _avg(b.volume for b in flag)
    volume_fade = min(spike_vol / flag_vol, 2.0) / 2.0 if flag_vol > 0 else 0.5

    holds_gain = 1.0 if flag[-1].close >= spike[0].open + (spike_move * spike[0].open * 0.6) else 0.3
    return round(min(spike_move / 0.10, 1.0) * 0.4 + tightness * 0.3 + volume_fade * 0.3 * holds_gain, 4)


def higher_lows_score(bars: list[Bar]) -> float:
    """Ascending base: each pullback low is higher than the last (stair-step up)."""
    if len(bars) < 6:
        return 0.0
    recent = bars[-6:]
    lows = [b.low for b in recent]
    rising = sum(1 for i in range(1, len(lows)) if lows[i] > lows[i - 1])
    if not rising:
        return 0.0
    stair = rising / (len(lows) - 1)

    drift = (recent[-1].close - recent[0].open) / recent[0].open if recent[0].open else 0.0
    drift_score = min(max(drift / 0.03, 0.0), 1.0)
    return round(stair * 0.6 + drift_score * 0.4, 4)


def breakout_score(bars: list[Bar]) -> float:
    """Price breaking above the session's prior high on expanding volume."""
    if len(bars) < 5:
        return 0.0
    prior = bars[:-1]
    last = bars[-1]
    prior_high = max(b.high for b in prior)
    if prior_high <= 0 or last.close <= prior_high:
        return 0.0

    prior_vol = _avg(b.volume for b in prior)
    vol_expansion = min(last.volume / prior_vol, 3.0) / 3.0 if prior_vol > 0 else 0.5
    break_strength = min((last.close - prior_high) / prior_high / 0.02, 1.0)
    return round(break_strength * 0.6 + vol_expansion * 0.4, 4)


def _swing_points(values: list[float], *, highs: bool, window: int = 2) -> list[int]:
    """Indices of local extremes that dominate `window` bars on each side."""
    points: list[int] = []
    for index in range(window, len(values) - window):
        neighborhood = values[index - window:index + window + 1]
        if values[index] == (max(neighborhood) if highs else min(neighborhood)) and (
            not points or index - points[-1] > window
        ):
            points.append(index)
    return points


def _shoulders_score(bars: list[Bar], *, top: bool) -> float:
    """Head-and-shoulders (top) or inverse (bottom) completed by a recent neckline break."""
    if len(bars) < 15:
        return 0.0
    pivots = [b.high for b in bars] if top else [b.low for b in bars]
    troughs = [b.low for b in bars] if top else [b.high for b in bars]
    close = bars[-1].close
    best = 0.0
    points = _swing_points(pivots, highs=top)
    for left_index, head_index, right_index in zip(points, points[1:], points[2:]):
        if right_index < len(bars) - 12:
            continue  # the right shoulder must be recent for the break to matter now
        left, head, right = pivots[left_index], pivots[head_index], pivots[right_index]
        if min(left, head, right) <= 0:
            continue
        if top:
            beyond = head - max(left, right)
            retested = any(value > right for value in pivots[right_index + 1:])
            neckline = min(min(troughs[left_index:head_index + 1]), min(troughs[head_index:right_index + 1]))
            depth = (neckline - close) / neckline if neckline > 0 else 0.0
        else:
            beyond = min(left, right) - head
            retested = any(value < right for value in pivots[right_index + 1:])
            neckline = max(max(troughs[left_index:head_index + 1]), max(troughs[head_index:right_index + 1]))
            depth = (close - neckline) / neckline if neckline > 0 else 0.0
        gap = abs(left - right) / max(left, right)
        if beyond < head * 0.005 or gap > 0.03 or retested or depth <= 0:
            continue  # head 0.5%+ beyond both shoulders, shoulders within 3%, unbroken since, neckline broken
        prominence = min(beyond / head / 0.03, 1.0)
        symmetry = 1 - gap / 0.03
        best = max(best, round(0.35 * symmetry + 0.25 * prominence + 0.4 * min(depth / 0.02, 1.0), 4))
    return best


def head_shoulders_score(bars: list[Bar]) -> float:
    """Bearish head-and-shoulders top: three swing highs (middle highest), close below the neckline."""
    return _shoulders_score(bars, top=True)


def inverse_head_shoulders_score(bars: list[Bar]) -> float:
    """Bullish inverse head-and-shoulders: three swing lows (middle lowest), close above the neckline."""
    return _shoulders_score(bars, top=False)


def detect_pattern(bars: list[Bar], symbol: str) -> PatternReport:
    """Score all patterns and report the strongest one found."""
    if not bars:
        return PatternReport(symbol.upper(), 0.5, None, "no bar data", has_data=False)

    scores = {
        "bull_flag": bull_flag_score(bars),
        "higher_lows": higher_lows_score(bars),
        "breakout": breakout_score(bars),
        "inverse_head_shoulders": inverse_head_shoulders_score(bars),
    }
    best_name = max(scores, key=scores.get)
    best = scores[best_name]
    if best <= 0.0:
        return PatternReport(symbol.upper(), 0.5, None, "no pattern detected", has_data=True)
    return PatternReport(symbol.upper(), best, best_name, f"{best_name} score {best}", has_data=True)


# --- Bear-side patterns ------------------------------------------------------
# Mirrors of the bullish detectors, for short setups and bearish confirmation.

def bear_flag_score(bars: list[Bar]) -> float:
    """Drop then tight consolidation on shrinking volume: the flag before continuation down."""
    if len(bars) < 8:
        return 0.0
    recent = bars[-8:]
    drop = recent[:4]
    flag = recent[-4:]

    drop_move = (drop[0].open - drop[-1].close) / drop[0].open if drop[0].open else 0.0
    if drop_move < 0.02:
        return 0.0

    flag_range = max(b.high for b in flag) - min(b.low for b in flag)
    flag_mid = _avg([b.close for b in flag])
    tightness = 1 - min(flag_range / flag_mid / 0.03, 1.0) if flag_mid else 0.0

    drop_vol = _avg(b.volume for b in drop)
    flag_vol = _avg(b.volume for b in flag)
    volume_fade = min(drop_vol / flag_vol, 2.0) / 2.0 if flag_vol > 0 else 0.5

    holds_loss = 1.0 if flag[-1].close <= drop[0].open - (drop_move * drop[0].open * 0.6) else 0.3
    return round(min(drop_move / 0.10, 1.0) * 0.4 + tightness * 0.3 + volume_fade * 0.3 * holds_loss, 4)


def lower_highs_score(bars: list[Bar]) -> float:
    """Descending top: each bounce high is lower than the last (stair-step down)."""
    if len(bars) < 6:
        return 0.0
    recent = bars[-6:]
    highs = [b.high for b in recent]
    falling = sum(1 for i in range(1, len(highs)) if highs[i] < highs[i - 1])
    if not falling:
        return 0.0
    stair = falling / (len(highs) - 1)

    drift = (recent[0].open - recent[-1].close) / recent[0].open if recent[0].open else 0.0
    drift_score = min(max(drift / 0.03, 0.0), 1.0)
    return round(stair * 0.6 + drift_score * 0.4, 4)


def breakdown_score(bars: list[Bar]) -> float:
    """Price breaking below the session's prior low on expanding volume."""
    if len(bars) < 5:
        return 0.0
    prior = bars[:-1]
    last = bars[-1]
    prior_low = min(b.low for b in prior)
    if prior_low <= 0 or last.close >= prior_low:
        return 0.0

    prior_vol = _avg(b.volume for b in prior)
    vol_expansion = min(last.volume / prior_vol, 3.0) / 3.0 if prior_vol > 0 else 0.5
    break_strength = min((prior_low - last.close) / prior_low / 0.02, 1.0)
    return round(break_strength * 0.6 + vol_expansion * 0.4, 4)


def detect_bear_pattern(bars: list[Bar], symbol: str) -> PatternReport:
    """Score all bearish patterns and report the strongest one found."""
    if not bars:
        return PatternReport(symbol.upper(), 0.5, None, "no bar data", has_data=False)

    scores = {
        "bear_flag": bear_flag_score(bars),
        "lower_highs": lower_highs_score(bars),
        "breakdown": breakdown_score(bars),
        "head_shoulders": head_shoulders_score(bars),
    }
    best_name = max(scores, key=scores.get)
    best = scores[best_name]
    if best <= 0.0:
        return PatternReport(symbol.upper(), 0.5, None, "no bearish pattern detected", has_data=True)
    return PatternReport(symbol.upper(), best, best_name, f"{best_name} score {best}", has_data=True)


def _signal_bars(broker: WebullSandboxBroker, symbol: str, timespan: str, bar_count: int) -> list[Bar]:
    """Use completed, chronological prints for both trend checks and pattern scores."""
    from .orderflow import market_time
    from .selection_signals import BENCHMARKS, history_bars

    symbol, timespan = symbol.upper(), timespan.upper()
    category = "US_ETF" if symbol in BENCHMARKS else US_STOCK_CATEGORY
    cutoff = datetime.now(timezone.utc)
    try:
        market = broker.session.data_client.market_data
        options: dict[str, Any] = {"count": str(bar_count)}
        if getattr(broker, "daily_peak_mode", False):
            options.update(trading_sessions=["PRE", "RTH", "ATH", "OVN"], real_time_required=True)
        batch = getattr(market, "get_batch_history_bar", None)
        if callable(batch):
            response = batch([symbol], category, timespan, **options)
        else:
            response = market.get_history_bar(symbol, category, timespan, **options)
        if getattr(response, "status_code", 200) != 200:
            return []
        bars = history_bars(response.json(), symbol, timespan, live=True)
        duration = timedelta(minutes=int(timespan[1:])) if timespan.startswith("M") else timedelta()
        by_time: dict[datetime, Bar] = {}
        for bar in bars:
            stamp = market_time(bar.time)
            if stamp is None or stamp + duration > cutoff or bar.volume <= 0:
                continue
            if bar.low <= 0 or bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
                return []
            if stamp in by_time and by_time[stamp] != bar:
                return []  # conflicting revisions cannot be ordered causally
            by_time[stamp] = bar
        return [by_time[t] for t in sorted(by_time)[-bar_count:]]
    except Exception:
        return []


def bear_pattern_score_for_symbol(
    broker: WebullSandboxBroker,
    symbol: str,
    *,
    timespan: str = "M5",
    bar_count: int = 30,
) -> PatternReport:
    """Fetch recent bars and run bearish pattern detection (5m default)."""
    bars = _signal_bars(broker, symbol, timespan, bar_count)
    return detect_bear_pattern(bars, symbol)


def trend_direction(
    broker: WebullSandboxBroker,
    symbol: str,
    *,
    timespan: str = "M5",
    bar_count: int = 10,
) -> str | None:
    """Recent tape direction from 5m bars: 'up', 'down', or None when unknown."""
    bars = _signal_bars(broker, symbol, timespan, bar_count)
    if len(bars) < 3:
        return None
    closes = [b.close for b in bars]
    average = _avg(closes[:-1])
    last = closes[-1]
    if last > average:
        return "up"
    if last < average:
        return "down"
    return None


def pattern_score_for_symbol(
    broker: WebullSandboxBroker,
    symbol: str,
    *,
    timespan: str = "M5",
    bar_count: int = 30,
) -> PatternReport:
    """Fetch recent bars for a symbol and run pattern detection (5m default)."""
    bars = _signal_bars(broker, symbol, timespan, bar_count)
    return detect_pattern(bars, symbol)


__all__ = [
    "Bar",
    "PatternReport",
    "bars_from_response",
    "bear_flag_score",
    "bear_pattern_score_for_symbol",
    "breakdown_score",
    "breakout_score",
    "bull_flag_score",
    "detect_bear_pattern",
    "detect_pattern",
    "head_shoulders_score",
    "higher_lows_score",
    "inverse_head_shoulders_score",
    "lower_highs_score",
    "pattern_score_for_symbol",
    "trend_direction",
]
