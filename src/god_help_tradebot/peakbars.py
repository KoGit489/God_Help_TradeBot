"""Completed-bar candidates. Pattern comparisons are in the position's favourable direction."""

from __future__ import annotations

from math import sqrt
from typing import Sequence

from .peak import PeakBar, _clamp, _ema_series, _mean, _mirror_bar, _pivot_highs, vwap_since  # pyright: ignore[reportPrivateUsage]


def bar_candidates(recent: Sequence[PeakBar], side: int, price: float, extreme: float, noise: float,
                   signals: dict[str, float], values: dict[str, float]) -> None:
    if len(recent) < 10:
        return
    bars = recent if side == 1 else [_mirror_bar(b) for b in recent]
    closes = [b.close for b in bars]
    touch = side * price
    retreat = _clamp(side * (extreme - price) / noise)
    last = bars[-1]
    pivots = _pivot_highs(bars)
    pair = (pivots[-2:] if len(pivots) >= 2 and pivots[-1] - pivots[-2] >= 3
            and len(bars) - pivots[-1] <= 8 and bars[pivots[-1]].high > bars[pivots[-2]].high else [])

    base = bars[-10:-3]
    support, resistance = min(b.low for b in base), max(b.high for b in base)
    narrow = resistance - support <= 3 * noise
    broke = min(closes[-3:]) < support
    retested = any(b.high >= support and b.close < support for b in bars[-2:]) and closes[-3] < support
    signals["structure_failure"] = max(
        _clamp((support - touch) / noise) if narrow and broke else 0.0,
        retreat if retested and touch < support else 0.0,
        retreat if max(b.high for b in bars[-3:]) > resistance and touch < resistance else 0.0)
    thrust = (closes[-3] - closes[-8]) / noise
    signals["vertical_stall"] = _clamp((thrust - 3) / 3) * _clamp(1 - (touch - closes[-3]) / noise)

    if len(bars) >= 35:
        macd = [a - b for a, b in zip(_ema_series(closes, 12), _ema_series(closes, 26))]
        histogram = [a - b for a, b in zip(macd, _ema_series(macd, 9))]
        turn = max(histogram[-4:-1]) >= 0 > histogram[-1]
        divergence = bool(pair and macd[pair[0]] > macd[pair[1]] and macd[pair[0]] > 0)
        signals["macd"] = max(float(turn), float(divergence)) * retreat
        values["macd_hist_atr"] = histogram[-1] / noise
    if len(bars) >= 50:
        slow = _ema_series(closes, 50)
        extension = (side * extreme - slow[-1]) / noise
        slope = (slow[-1] - slow[-4]) / noise
        signals["ema50"] = _clamp((extension - 2) / 3) * _clamp(1 - slope) * retreat
        values.update(ema50=side * slow[-1], ema50_slope_atr=slope)

    # A five-minute close exists only after five contiguous M1 observations in that clock bucket.
    five = [b.close for i, b in enumerate(bars) if i >= 4 and b.minute % 5 == 4
            and b.minute - bars[i - 4].minute == 4]
    if len(five) >= 4 and len(bars) >= 24 and bars[-1].minute - bars[-24].minute == 23:
        slow_change = (five[-1] - five[-3]) / noise
        fast_change = (closes[-1] - closes[-3]) / noise
        signals["multiframe"] = _clamp(-fast_change) * _clamp(slow_change) * retreat
        values.update(m1_change_atr=fast_change, m5_change_atr=slow_change)

    if len(bars) >= 20:
        baseline = closes[-20:-1]
        mean = _mean(baseline)
        sigma = sqrt(_mean([(v - mean) ** 2 for v in baseline]))
        if sigma > 0:
            band = mean + 2 * sigma
            signals["band_rejection"] = _clamp((band - touch) / noise) if last.high >= band else 0.0
        path = sum(abs(y - x) for x, y in zip(closes[-11:-1], closes[-10:]))
        if path:
            efficiency = (closes[-1] - closes[-11]) / path
            signals["regime"] = (_clamp((0.3 - abs(efficiency)) / 0.3) * retreat
                                 - _clamp((efficiency - 0.65) / 0.35))
            values["trend_efficiency"] = efficiency
        prior_width = _mean([b.high - b.low for b in bars[-20:-4]])
        if prior_width > 0:
            width = _mean([b.high - b.low for b in bars[-4:]]) / prior_width
            signals["range_regime"] = max(_clamp((0.7 - width) / 0.7),
                                          _clamp((width - 1.5) / 1.5)) * retreat
            values["range_ratio"] = width

    # Anchor to the base of the most recent eight-bar breakout, not to an end-of-day low.
    for i in range(len(bars) - 1, 7, -1):
        base = bars[i - 8:i]
        if closes[i] > max(b.high for b in base):
            anchor = min(range(i - 8, i), key=lambda j: bars[j].low)
            if all(b.volume > 0 for b in bars[anchor:]):
                average = vwap_since(bars[anchor:], None)
                if average is not None:
                    signals["anchored_vwap"] = _clamp((average - touch) / noise) * retreat
                    values.update(anchored_vwap=side * average, anchor_minute=bars[anchor].minute)
            break
    if len(bars) < 20 or not all(b.volume > 0 for b in recent):
        return
    up = [b.volume for b in bars[-10:] if b.close > b.open]
    down = [b.volume for b in bars[-10:] if b.close < b.open]
    if up and down:
        signals["distribution"] = _clamp(_mean(down) / _mean(up) - 1) * retreat

    if not pair or pair[0] < 14:
        return
    first, second = pair
    typical = [(b.high + b.low + b.close) / 3 for b in recent]

    def mfi(end: int) -> float | None:
        positive = negative = 0.0
        for i in range(end - 13, end + 1):
            flow = typical[i] * recent[i].volume
            if typical[i] > typical[i - 1]:
                positive += flow
            elif typical[i] < typical[i - 1]:
                negative += flow
        return 100 * positive / (positive + negative) if positive + negative else None

    left, right = mfi(first), mfi(second)
    if left is not None and right is not None:
        signals["mfi_divergence"] = _clamp(side * (left - right) / 15)
    volume = sum(b.volume for b in bars[first + 1:second + 1])
    obv = ad = 0.0
    for i in range(first + 1, second + 1):
        b = bars[i]
        obv += b.volume * ((closes[i] > closes[i - 1]) - (closes[i] < closes[i - 1]))
        if b.high > b.low:
            ad += b.volume * (2 * b.close - b.high - b.low) / (b.high - b.low)
    signals["obv_divergence"] = _clamp(-obv / volume * 3)
    signals["ad_divergence"] = _clamp(-ad / volume * 3)
