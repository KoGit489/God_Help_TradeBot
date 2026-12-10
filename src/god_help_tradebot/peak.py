"""Multi-signal peak detector for the regular-session exit.

A peak is judged by a balanced interplay of independent evidence, never by one number:

* retracement from the favourable extreme (scaled by the run and by market noise),
* volume: fading volume while price still climbs, distribution on the way down, blow-off climaxes,
* RSI: an overbought turn or a price/RSI divergence (RSI that is still rising is *not* a signal),
* candles and chart patterns: shooting star, engulfing, double top, lower highs,
* trend: loss of the 9-bar EMA or of VWAP,
* order flow: smoothed depth-1 book imbalance, spread widening and (only when fresh) tape buy share,
* momentum deceleration,
* news: a bounded, freshness-weighted amplifier that can accelerate or delay an exit but can never
  start one.

Every signal is a 0-1 strength; the weighted sum is a 0-100 score. A healthy momentum run (new highs on
steady volume with closes near the highs) raises the bar, so strength is ridden rather than sold. Shorts
are evaluated on the mirrored series (price -> -price, bid <-> ask), so long and short behave identically.

The module is pure: no I/O, no clocks, no broker. The live monitor, the strategy lab and the tests all
call the same functions. Peak timing can be measured and tuned, not guaranteed: a detector that always
sells the exact high of the day does not exist, so the graded peak logger and its persistent sensitivity
adaptation (see `state.py`) keep the result honest.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Sequence

LONG = "long"
SHORT = "short"

WEIGHTS: dict[str, float] = {
    "retrace": 22.0, "volume": 20.0, "rsi": 14.0, "candle": 14.0, "trend": 10.0, "flow": 12.0, "decel": 8.0,
}
SIGNAL_NAMES = tuple(WEIGHTS)
MIN_AVAILABLE_WEIGHT = 60.0  # below this much usable evidence the detector abstains
BREADTH_STRENGTH = 0.4       # a signal group "votes" at or above this strength
MIN_BREADTH = 3              # independent groups that must vote before any exit
DECISIVE_MARGIN = 15.0       # a score this far above the threshold needs no second confirmation poll
NEWS_ADVERSE_POINTS = 12.0
NEWS_SUPPORT_POINTS = 6.0
LOOKBACK_BARS = 60
THRESHOLD_BOUNDS = (45.0, 85.0)
SENSITIVITY_LIMIT = 4
SENSITIVITY_STEP = 3.0


@dataclass(frozen=True)
class PeakBar:
    """One completed bar; `minute` is any strictly increasing minute index (epoch minutes live)."""
    minute: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


@dataclass(frozen=True)
class BookSample:
    """One top-of-book observation."""
    bid: float
    ask: float
    bid_size: float
    ask_size: float


@dataclass(frozen=True)
class NewsSignal:
    """Direction-aware news evidence: pressure +1 means a reversal against the position is likely, -1 means
    the news supports continuing; freshness (0-1) is how recent and well covered the evidence is."""
    pressure: float = 0.0
    freshness: float = 0.0
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class PeakParams:
    exit_score: float = 62.0
    confirm_polls: int = 2
    min_run_percent: float = 3.0
    reversal_percent: float = 1.0
    sensitivity: int = 0
    news_weight: float = 1.0

    def threshold(self) -> float:
        """Base score minus 3 points per sensitivity step (positive sensitivity exits earlier)."""
        sensitivity = max(-SENSITIVITY_LIMIT, min(SENSITIVITY_LIMIT, int(self.sensitivity)))
        return max(THRESHOLD_BOUNDS[0], min(THRESHOLD_BOUNDS[1], self.exit_score - SENSITIVITY_STEP * sensitivity))

    def arming_percent(self) -> float:
        sensitivity = max(-SENSITIVITY_LIMIT, min(SENSITIVITY_LIMIT, int(self.sensitivity)))
        return max(0.3, self.min_run_percent * (1 - 0.1 * sensitivity))


@dataclass(frozen=True)
class PeakReading:
    direction: str
    armed: bool
    abstained: bool
    score: float
    technical_score: float
    threshold: float
    breadth: int
    signals: dict[str, float] = field(default_factory=dict)
    run_percent: float = 0.0
    giveback_percent: float = 0.0
    giveback_fraction: float = 0.0
    health: int = 0
    news_points: float = 0.0
    reasons: tuple[str, ...] = ()
    signal: bool = False
    decisive: bool = False
    study_summary: str = ""

    def summary(self) -> str:
        if not self.armed:
            return f"not armed; run={self.run_percent:.2f}%; {self.study_summary}"
        if self.abstained:
            return f"abstain (too little data); run={self.run_percent:.2f}%; {self.study_summary}"
        votes = " ".join(f"{name}={self.signals[name]:.2f}" for name in SIGNAL_NAMES if name in self.signals)
        reasons = f"; {', '.join(self.reasons)}" if self.reasons else ""
        return (f"score={self.score:.1f}/{self.threshold:.1f} breadth={self.breadth} health={self.health} "
                f"run={self.run_percent:.2f}% giveback={self.giveback_percent:.2f}% "
                f"({self.giveback_fraction * 100:.0f}% of run) news={self.news_points:+.1f} {votes}{reasons}; "
                f"{self.study_summary}")


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def _finite(*values: float) -> bool:
    return all(isinstance(value, (int, float)) and math.isfinite(value) for value in values)


def _mirror_bar(bar: PeakBar) -> PeakBar:
    return PeakBar(bar.minute, -bar.open, -bar.low, -bar.high, -bar.close, bar.volume)


def _mirror_book(sample: BookSample) -> BookSample:
    return BookSample(-sample.ask, -sample.bid, sample.ask_size, sample.bid_size)


def _atr(bars: Sequence[PeakBar], length: int = 14) -> float | None:
    if len(bars) < 4:
        return None
    window = bars[-(length + 1):]
    ranges = []
    for previous, bar in zip(window, window[1:]):
        ranges.append(max(bar.high - bar.low, abs(bar.high - previous.close), abs(bar.low - previous.close)))
    atr = _mean(ranges)
    return atr if atr > 0 else None


def _rsi_series(closes: Sequence[float], length: int = 14) -> list[float]:
    if len(closes) < length + 1:
        return []

    def value(gain: float, loss: float) -> float:
        if loss == 0:
            return 100.0 if gain > 0 else 50.0
        return 100.0 - 100.0 / (1.0 + gain / loss)

    gains = sum(max(closes[i] - closes[i - 1], 0.0) for i in range(1, length + 1)) / length
    losses = sum(max(closes[i - 1] - closes[i], 0.0) for i in range(1, length + 1)) / length
    series = [value(gains, losses)]
    for i in range(length + 1, len(closes)):
        change = closes[i] - closes[i - 1]
        gains = (gains * (length - 1) + max(change, 0.0)) / length
        losses = (losses * (length - 1) + max(-change, 0.0)) / length
        series.append(value(gains, losses))
    return series


def _ema_series(values: Sequence[float], length: int) -> list[float]:
    if not values:
        return []
    k = 2.0 / (length + 1)
    result = [values[0]]
    for item in values[1:]:
        result.append(item * k + result[-1] * (1 - k))
    return result


def vwap_since(bars: Sequence[PeakBar], session_start_minute: int | None) -> float | None:
    """Volume-weighted typical price of the bars at or after `session_start_minute` (all bars when None)."""
    volume = notional = 0.0
    for bar in bars:
        if session_start_minute is not None and bar.minute < session_start_minute:
            continue
        if bar.volume > 0:
            volume += bar.volume
            notional += (bar.high + bar.low + bar.close) / 3.0 * bar.volume
    return notional / volume if volume > 0 else None


def _pivot_highs(bars: Sequence[PeakBar], span: int = 2) -> list[int]:
    pivots = []
    for i in range(span, len(bars) - span):
        high = bars[i].high
        if all(high >= bars[j].high for j in range(i - span, i + span + 1) if j != i) and any(
                high > bars[j].high for j in range(i - span, i + span + 1) if j != i):
            pivots.append(i)
    return pivots


def _bars_since_extreme(bars: Sequence[PeakBar], extreme: float) -> int:
    tolerance = 1e-9 * max(abs(extreme), 1.0)
    for back, bar in enumerate(reversed(bars)):
        if bar.high >= extreme - tolerance:
            return back
    return len(bars)


def _retrace_signal(run: float, giveback: float, noise: float) -> float:
    """Significant against both the size of the run and the market's own noise."""
    return _clamp(min(giveback / run / 0.15, giveback / (1.5 * noise)))


def _volume_signal(bars: Sequence[PeakBar], price: float, extreme: float, noise: float,
                   since_extreme: int, reasons: list[str]) -> tuple[float | None, float | None]:
    """Returns (strength, recent/prior volume ratio). None when volume is unavailable."""
    if len(bars) < 8:
        return None, None
    prior = bars[-13:-3] if len(bars) >= 13 else bars[:-3]
    recent = bars[-3:]
    baseline = _mean([bar.volume for bar in prior])
    if baseline <= 0:
        return None, None
    ratio = _mean([bar.volume for bar in recent]) / baseline
    best = 0.0
    if extreme - price <= 0.5 * noise or since_extreme <= 2:
        # Price is still at the highs: dwindling participation is the classic divergence.
        best = _clamp((0.75 - ratio) / 0.45)
        if best >= BREADTH_STRENGTH:
            reasons.append("volume fading at the highs")
    if since_extreme >= 1 and extreme - price >= 0.5 * noise:
        # Price is rolling over: heavy volume on the down bars is distribution, light volume is a mere pause.
        down = [bar for bar in bars[-since_extreme:] if bar.close < bar.open]
        if down:
            distribution = _clamp((_mean([bar.volume for bar in down]) / baseline - 1.0) / 0.8)
            if distribution >= BREADTH_STRENGTH and distribution > best:
                reasons.append("selling on rising volume")
            best = max(best, distribution)
    for bar in bars[-4:]:
        span = bar.high - bar.low
        if span <= 0 or bar.volume < 2.5 * baseline or extreme - bar.high > 0.75 * noise:
            continue
        if (bar.high - max(bar.open, bar.close)) >= 0.5 * span or bar.close < (bar.high + bar.low) / 2:
            climax = 1.0 if bar.volume >= 3.0 * baseline else 0.8
            if climax > best:
                reasons.append("blow-off volume with rejection")
            best = max(best, climax)
    return best, ratio


def _rsi_signal(bars: Sequence[PeakBar], reasons: list[str]) -> float | None:
    series = _rsi_series([bar.close for bar in bars])
    if len(series) < 6:
        return None
    window = series[-8:]
    peak = max(window)
    now = window[-1]
    best = 0.0
    if peak >= 70 and peak - now >= 6:
        best = _clamp((peak - now) / 15.0)
        reasons.append(f"RSI turned down from {peak:.0f}")
    aligned = bars[-len(series):]
    pivots = _pivot_highs(aligned)
    if len(pivots) >= 2 and pivots[-1] - pivots[-2] >= 3 and len(series) - 1 - pivots[-1] <= 8:
        first, second = pivots[-2], pivots[-1]
        if aligned[second].high > aligned[first].high and series[second] < series[first] - 3 and series[first] >= 60:
            best = max(best, 0.9)
            reasons.append("bearish RSI divergence")
    return best


def _candle_signal(bars: Sequence[PeakBar], extreme: float, noise: float, since_extreme: int,
                   reasons: list[str]) -> float | None:
    if len(bars) < 2:
        return None
    last, previous = bars[-1], bars[-2]
    best = 0.0
    span = last.high - last.low
    near = since_extreme <= 4 and extreme - max(last.high, previous.high) <= 0.75 * noise
    if near and span > 0:
        body = abs(last.close - last.open)
        upper = last.high - max(last.open, last.close)
        if upper >= 0.5 * span and upper >= 2 * body and (last.close - last.low) / span <= 0.45:
            best = 0.8
            reasons.append("shooting star")
        if previous.close > previous.open and last.close < last.open:
            previous_body = previous.close - previous.open
            if last.open >= previous.close and last.close <= previous.open:
                best = max(best, 0.9)
                reasons.append("bearish engulfing")
            elif last.open - last.close >= 0.6 * previous_body:
                best = max(best, 0.6)
                reasons.append("dark cloud cover")
    if len(bars) >= 4 and since_extreme >= 1:
        lower = 0
        for i in range(len(bars) - 1, 0, -1):
            if bars[i].high < bars[i - 1].high and bars[i].close < bars[i - 1].close:
                lower += 1
            else:
                break
        if lower >= 3:
            best = max(best, 0.7)
            reasons.append("lower highs and lower closes")
        elif lower == 2:
            best = max(best, 0.45)
    pivots = _pivot_highs(bars)
    if len(pivots) >= 2 and pivots[-1] - pivots[-2] >= 3 and len(bars) - pivots[-1] <= 8:
        first, second = pivots[-2], pivots[-1]
        tolerance = max(0.35 * noise, 0.003 * abs(extreme))
        if abs(bars[first].high - bars[second].high) <= tolerance:
            trough = min(bar.low for bar in bars[first:second + 1])
            depth = min(bars[first].high, bars[second].high) - trough
            if depth >= 0.8 * noise:
                if last.close < trough:
                    best = max(best, 1.0)
                    reasons.append("double top neckline broken")
                elif last.close < bars[second].high - 0.4 * depth:
                    best = max(best, 0.8)
                    reasons.append("double top")
    return best


def _trend_signal(bars: Sequence[PeakBar], price: float, vwap: float | None, reasons: list[str]) -> float | None:
    if len(bars) < 10:
        return None
    closes = [bar.close for bar in bars]
    ema9 = _ema_series(closes, 9)
    ema21 = _ema_series(closes, 21)
    below = 0
    for close, average in zip(reversed(closes), reversed(ema9)):
        if close < average:
            below += 1
        else:
            break
    best = 0.6 if below >= 2 else 0.3 if below == 1 else 0.0
    if below >= 1 and closes[-1] < ema21[-1]:
        best = min(1.0, best + 0.2)
    if best >= 0.6:
        reasons.append("lost the 9-bar EMA")
    if vwap is not None and price < vwap:
        crossed = any(close > vwap for close in closes[-8:])
        if crossed:
            fresh = closes[-1] < vwap and any(close >= vwap for close in closes[-3:])
            best = max(best, 1.0 if fresh else 0.6)
            reasons.append("lost VWAP")
    return best


def _flow_signal(book: Sequence[BookSample], tape_buy_share: float | None, reasons: list[str]) -> float | None:
    samples = [sample for sample in book[-8:] if _finite(sample.bid, sample.ask, sample.bid_size, sample.ask_size)
               and sample.bid_size >= 0 and sample.ask_size >= 0 and sample.bid_size + sample.ask_size > 0]
    tape = None
    if tape_buy_share is not None and _finite(tape_buy_share):
        tape = _clamp((0.45 - tape_buy_share) / 0.2)
    if len(samples) < 3:
        if tape is not None and tape >= BREADTH_STRENGTH:
            reasons.append("tape sellers dominate")
        return tape
    ask_share = _mean([s.ask_size / (s.bid_size + s.ask_size) for s in samples[-6:]])
    best = _clamp((ask_share - 0.55) / 0.25)
    if best >= BREADTH_STRENGTH:
        reasons.append("offers outweigh bids")
    spreads = [(s.ask - s.bid) / abs(s.ask) for s in samples if s.ask != 0]
    if len(spreads) >= 4:
        typical = sorted(spreads[:-1])[len(spreads[:-1]) // 2]
        if typical > 0 and spreads[-1] >= 2 * typical and spreads[-1] >= 0.003:
            best = min(1.0, best + 0.3)
            reasons.append("spread widening")
    if tape is not None:
        best = max(best, tape)
    return best


def _decel_signal(bars: Sequence[PeakBar], reasons: list[str]) -> float | None:
    if len(bars) < 9:
        return None
    closes = [bar.close for bar in bars]
    recent = (closes[-1] - closes[-4]) / 3.0
    prior = (closes[-4] - closes[-9]) / 5.0
    if prior <= 0:
        return 1.0 if recent < 0 else 0.0
    # Zero when the last three bars still move at 60% or more of the prior pace; one once the move has reversed.
    strength = _clamp((0.6 - recent / prior) / 0.6)
    if strength >= BREADTH_STRENGTH:
        reasons.append("momentum decelerating")
    return strength


def _health(bars: Sequence[PeakBar], price: float, extreme: float, noise: float, ratio: float | None,
            since_extreme: int) -> int:
    """How strongly the run is still healthy: fresh highs, steady volume, closes near the highs."""
    if len(bars) < 3:
        return 0
    points = 0
    if since_extreme <= 2 and extreme - price <= 0.5 * noise:
        points += 1
    if ratio is not None and ratio >= 0.9:
        points += 1
    last = bars[-1]
    span = last.high - last.low
    if span > 0 and (last.close - last.low) / span >= 0.5 and last.close >= last.open:
        points += 1
    return points


@dataclass(frozen=True)
class PeakAnalysis:
    """The parameter-free half of a reading: the evidence at one moment. The strategy lab analyses each bar
    once and then judges it under every candidate parameter set (`judge_peak`)."""
    direction: str
    run_percent: float = 0.0
    giveback_percent: float = 0.0
    giveback_fraction: float = 0.0
    evaluated: bool = False
    available: float = 0.0
    technical: float = 0.0
    breadth: int = 0
    health: int = 0
    signals: dict[str, float] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()
    study_points: float = 0.0
    study_summary: str = ""
    study_coverage: tuple[str, ...] = ()


def _analyze_technical_peak(
    *,
    direction: str,
    entry_price: float,
    extreme: float,
    price: float,
    bars: Sequence[PeakBar] = (),
    book: Sequence[BookSample] = (),
    session_start_minute: int | None = None,
    tape_buy_share: float | None = None,
    vwap: float | None = None,
    extreme_minute: int | None = None,
    reversal_percent: float = 1.0,
    arm_floor_percent: float = 0.0,
) -> PeakAnalysis:
    """Collect the evidence at one moment of a position.

    `bars` are completed bars, oldest first. `extreme` is the best price reached since entry in the favourable
    direction (high for a long, low for a short) and `extreme_minute` the minute index it was reached (inferred
    from the bars when omitted). `vwap` is the session VWAP (the trailing bars' VWAP when omitted). Runs smaller
    than `arm_floor_percent` are returned unevaluated.
    """
    if direction not in (LONG, SHORT):
        raise ValueError("direction must be 'long' or 'short'")
    if not _finite(entry_price, extreme, price) or entry_price <= 0 or extreme <= 0 or price <= 0:
        return PeakAnalysis(direction)
    bars = list(bars)[-LOOKBACK_BARS:]
    if any(not _finite(bar.open, bar.high, bar.low, bar.close, bar.volume) or bar.low > bar.high for bar in bars):
        return PeakAnalysis(direction)
    book = list(book)[-8:]
    if direction == SHORT:
        entry_price, extreme, price = -entry_price, -extreme, -price
        bars = [_mirror_bar(bar) for bar in bars]
        book = [_mirror_book(sample) for sample in book]
        tape_buy_share = None if tape_buy_share is None else 1.0 - tape_buy_share
        vwap = None if vwap is None else -vwap
    extreme = max(extreme, price)
    run = extreme - entry_price
    run_percent = run / abs(entry_price) * 100.0
    if run <= 0 or run_percent < arm_floor_percent:
        return PeakAnalysis(direction, run_percent)
    atr = _atr(bars)
    if atr is not None and run < 1.5 * atr:
        return PeakAnalysis(direction, run_percent)
    noise = atr if atr is not None else max(reversal_percent, 0.1) / 100.0 * abs(extreme)
    giveback = max(0.0, extreme - price)
    giveback_fraction = giveback / run
    reasons: list[str] = []
    if extreme_minute is None:
        since_extreme = _bars_since_extreme(bars, extreme)
    else:
        since_extreme = sum(1 for bar in bars if bar.minute > extreme_minute)
    session_vwap = vwap if vwap is not None else vwap_since(bars, session_start_minute)

    signals: dict[str, float] = {"retrace": _retrace_signal(run, giveback, noise)}
    if signals["retrace"] >= BREADTH_STRENGTH:
        reasons.append(f"gave back {giveback_fraction * 100:.0f}% of the run")
    volume, ratio = _volume_signal(bars, price, extreme, noise, since_extreme, reasons)
    for name, value in (
        ("volume", volume),
        ("rsi", _rsi_signal(bars, reasons)),
        ("candle", _candle_signal(bars, extreme, noise, since_extreme, reasons)),
        ("trend", _trend_signal(bars, price, session_vwap, reasons)),
        ("flow", _flow_signal(book, tape_buy_share, reasons)),
        ("decel", _decel_signal(bars, reasons)),
    ):
        if value is not None:
            signals[name] = _clamp(value)
    available = sum(WEIGHTS[name] for name in signals)
    giveback_percent = giveback / abs(extreme) * 100.0
    if available < MIN_AVAILABLE_WEIGHT:
        return PeakAnalysis(direction, run_percent, giveback_percent, giveback_fraction, True, available,
                            signals=signals, reasons=tuple(reasons))
    technical = 100.0 * sum(WEIGHTS[name] * value for name, value in signals.items()) / available
    breadth = sum(value >= BREADTH_STRENGTH for value in signals.values())
    health = _health(bars, price, extreme, noise, ratio, since_extreme)
    return PeakAnalysis(direction, run_percent, giveback_percent, giveback_fraction, True, available, technical,
                        breadth, health, signals, tuple(reasons))


def analyze_peak(
    *, direction: str, entry_price: float, extreme: float, price: float,
    bars: Sequence[PeakBar] = (), book: Sequence[BookSample] = (),
    session_start_minute: int | None = None, tape_buy_share: float | None = None,
    vwap: float | None = None, extreme_minute: int | None = None,
    reversal_percent: float = 1.0, arm_floor_percent: float = 0.0,
    context: Mapping[str, Any] | None = None, now: float | None = None,
) -> PeakAnalysis:
    from .peakstudies import study_peak

    if now is not None:
        bars = [bar for bar in bars if (bar.minute + 1) * 60 <= now]
    analysis = _analyze_technical_peak(
        direction=direction, entry_price=entry_price, extreme=extreme, price=price, bars=bars, book=book,
        session_start_minute=session_start_minute, tape_buy_share=tape_buy_share, vwap=vwap,
        extreme_minute=extreme_minute, reversal_percent=reversal_percent, arm_floor_percent=arm_floor_percent)
    studies = study_peak(direction=direction, price=price, extreme=extreme, bars=bars, book=book,
                         session_start_minute=session_start_minute, context=context, now=now, vwap=vwap)
    return replace(analysis, study_points=studies.points, study_summary=studies.summary(),
                   study_coverage=tuple(studies.signals))


def judge_peak(analysis: PeakAnalysis, params: PeakParams | None = None, *, news: NewsSignal | None = None,
               minutes_to_close: float | None = None) -> PeakReading:
    """Apply the tunable parameters, the closing-time relief and the news amplifier to an analysis."""
    params = params or PeakParams()
    threshold = params.threshold()
    direction = analysis.direction
    if not analysis.evaluated or analysis.run_percent < params.arming_percent():
        return PeakReading(direction, False, False, 0.0, 0.0, threshold, 0, run_percent=analysis.run_percent,
                           study_summary=analysis.study_summary)
    if analysis.available < MIN_AVAILABLE_WEIGHT:
        return PeakReading(direction, True, True, 0.0, 0.0, threshold, 0, analysis.signals, analysis.run_percent,
                           analysis.giveback_percent, analysis.giveback_fraction, 0, 0.0, analysis.reasons,
                           study_summary=analysis.study_summary)
    required = threshold + (10.0 if analysis.health >= 3 else 4.0 if analysis.health == 2 else 0.0)
    if minutes_to_close is not None and minutes_to_close < 30:
        required -= 6.0 * (30.0 - max(minutes_to_close, 0.0)) / 30.0
    reasons = list(analysis.reasons)
    news_points = 0.0
    if news is not None and analysis.breadth >= 1 and _finite(news.pressure, news.freshness):
        pressure = _clamp(news.pressure, -1.0, 1.0)
        freshness = _clamp(news.freshness)
        weight = _clamp(params.news_weight, 0.0, 1.5)
        news_points = pressure * freshness * weight * (NEWS_ADVERSE_POINTS if pressure > 0 else NEWS_SUPPORT_POINTS)
        if abs(news_points) >= 1.0:
            reasons.extend(f"news: {reason}" for reason in news.reasons[:2])
    qualified = analysis.breadth >= MIN_BREADTH
    score = analysis.technical + news_points + (analysis.study_points if qualified else 0.0)
    return PeakReading(direction, True, False, round(score, 2), round(analysis.technical, 2), round(required, 2),
                       analysis.breadth, analysis.signals, analysis.run_percent, analysis.giveback_percent,
                       analysis.giveback_fraction, analysis.health, round(news_points, 2),
                       tuple(dict.fromkeys(reasons)), qualified and score >= required,
                       qualified and analysis.technical >= required + DECISIVE_MARGIN, analysis.study_summary)


def evaluate_peak(
    *,
    direction: str,
    entry_price: float,
    extreme: float,
    price: float,
    bars: Sequence[PeakBar] = (),
    book: Sequence[BookSample] = (),
    news: NewsSignal | None = None,
    params: PeakParams | None = None,
    minutes_to_close: float | None = None,
    session_start_minute: int | None = None,
    tape_buy_share: float | None = None,
    vwap: float | None = None,
    extreme_minute: int | None = None,
    context: Mapping[str, Any] | None = None,
    now: float | None = None,
) -> PeakReading:
    """Analyse and judge one moment of a position in a single call."""
    params = params or PeakParams()
    analysis = analyze_peak(
        direction=direction, entry_price=entry_price, extreme=extreme, price=price, bars=bars, book=book,
        session_start_minute=session_start_minute, tape_buy_share=tape_buy_share, vwap=vwap,
        extreme_minute=extreme_minute, reversal_percent=params.reversal_percent,
        arm_floor_percent=params.arming_percent(),
        context=context, now=now,
    )
    return judge_peak(analysis, params, news=news, minutes_to_close=minutes_to_close)


class PeakTracker:
    """Per-position state: the favourable extreme since entry (and the minute it was reached) plus
    consecutive-poll confirmation."""

    def __init__(self, direction: str, entry_price: float, entry_minute: int) -> None:
        if direction not in (LONG, SHORT):
            raise ValueError("direction must be 'long' or 'short'")
        self.direction = direction
        self.entry_price = entry_price
        self.entry_minute = entry_minute
        self.extreme = entry_price
        self.extreme_minute: int | None = None
        self.consecutive = 0
        self.best_score = 0.0
        self.reading: PeakReading | None = None

    def _improve(self, value: float, minute: int) -> None:
        if not _finite(value) or value <= 0:
            return
        if value > self.extreme if self.direction == LONG else value < self.extreme:
            self.extreme = value
            self.extreme_minute = minute

    def observe(self, price: float, bars: Sequence[PeakBar] = (), minute: int | None = None) -> None:
        """Fold in completed bars and the live price; `minute` is the in-progress minute index of `price`."""
        for bar in bars:
            if bar.minute >= self.entry_minute:
                self._improve(bar.high if self.direction == LONG else bar.low, bar.minute)
        if minute is None:
            minute = bars[-1].minute + 1 if bars else self.entry_minute
        self._improve(price, minute)

    def update(self, *, price: float, bars: Sequence[PeakBar] = (), book: Sequence[BookSample] = (),
               news: NewsSignal | None = None, params: PeakParams | None = None,
               minutes_to_close: float | None = None, session_start_minute: int | None = None,
               tape_buy_share: float | None = None, vwap: float | None = None,
               minute: int | None = None, context: Mapping[str, Any] | None = None,
               now: float | None = None) -> PeakReading:
        params = params or PeakParams()
        if now is not None:
            bars = [bar for bar in bars if (bar.minute + 1) * 60 <= now]
        self.observe(price, bars, minute)
        reading = evaluate_peak(
            direction=self.direction, entry_price=self.entry_price, extreme=self.extreme, price=price, bars=bars,
            book=book, news=news, params=params, minutes_to_close=minutes_to_close,
            session_start_minute=session_start_minute, tape_buy_share=tape_buy_share, vwap=vwap,
            extreme_minute=self.extreme_minute,
            context=context, now=now,
        )
        self.consecutive = self.consecutive + 1 if reading.signal else 0
        self.best_score = max(self.best_score, reading.score)
        self.reading = reading
        return reading

    def exit_ready(self, params: PeakParams) -> bool:
        reading = self.reading
        return bool(reading is not None and reading.signal and (
            reading.decisive or self.consecutive >= max(1, int(params.confirm_polls))))


def analyze_series(direction: str, bars: Sequence[PeakBar], entry_index: int, entry_price: float, *,
                   deadline_index: int | None = None, session_start_minute: int | None = None,
                   reversal_percent: float = 1.0, arm_floor_percent: float = 0.0,
                   contexts: Mapping[int, Mapping[str, Any]] | None = None) -> list[PeakAnalysis]:
    """One analysis per completed bar from the entry bar up to (not including) the deadline bar, each using only
    what was known at that bar's close. `bars` may start before the entry to warm the indicators up."""
    if not 0 <= entry_index < len(bars):
        return []
    last = len(bars) - 1 if deadline_index is None else min(deadline_index, len(bars) - 1)
    long = direction == LONG
    notional = volume = 0.0
    for bar in bars[:entry_index]:
        if bar.volume > 0 and (session_start_minute is None or bar.minute >= session_start_minute):
            notional += (bar.high + bar.low + bar.close) / 3.0 * bar.volume
            volume += bar.volume
    extreme = entry_price
    extreme_minute: int | None = None
    analyses: list[PeakAnalysis] = []
    for index in range(entry_index, last):
        bar = bars[index]
        if bar.volume > 0 and (session_start_minute is None or bar.minute >= session_start_minute):
            notional += (bar.high + bar.low + bar.close) / 3.0 * bar.volume
            volume += bar.volume
        favourable = bar.high if long else bar.low
        if favourable > extreme if long else favourable < extreme:
            extreme, extreme_minute = favourable, bar.minute
        analyses.append(analyze_peak(
            direction=direction, entry_price=entry_price, extreme=extreme, price=bar.close,
            bars=bars[:index + 1], session_start_minute=session_start_minute,
            vwap=notional / volume if volume > 0 else None, extreme_minute=extreme_minute,
            reversal_percent=reversal_percent, arm_floor_percent=arm_floor_percent,
            context=(contexts or {}).get(bar.minute + 1), now=(bar.minute + 1) * 60.0,
        ))
    return analyses


@dataclass(frozen=True)
class SimulatedExit:
    index: int
    price: float
    reading: PeakReading


def first_peak_exit(direction: str, bars: Sequence[PeakBar], entry_index: int, entry_price: float,
                    params: PeakParams, *, deadline_index: int | None = None,
                    session_start_minute: int | None = None, close_minute: int | None = None,
                    analyses: Sequence[PeakAnalysis] | None = None) -> SimulatedExit | None:
    """Replay the detector over a bar series at one evaluation per completed bar.

    The signal is read at a bar's close and filled at the next bar's open, a conservative stand-in for the live
    poll-and-limit delay. News is off (history has none) and one confirming poll is enough because a completed
    bar is already smoother than a 5-second poll. Pass `analyses` (from `analyze_series`, computed with an
    `arm_floor_percent` no larger than `params.arming_percent()`) to judge many parameter sets cheaply.
    """
    if analyses is None:
        analyses = analyze_series(direction, bars, entry_index, entry_price, deadline_index=deadline_index,
                                  session_start_minute=session_start_minute,
                                  reversal_percent=params.reversal_percent,
                                  arm_floor_percent=params.arming_percent())
    judged = replace(params, confirm_polls=1, news_weight=0.0)
    for offset, analysis in enumerate(analyses):
        index = entry_index + offset
        minutes_to_close = None if close_minute is None else float(close_minute - bars[index].minute)
        reading = judge_peak(analysis, judged, minutes_to_close=minutes_to_close)
        if reading.signal:
            return SimulatedExit(index, bars[index + 1].open, reading)
    return None
