"""Synthetic minute-bar scenarios shared by the detector tests and the live-monitor peak tests."""
from god_help_tradebot.peak import PeakBar
from dataclasses import replace
from god_help_tradebot.config import BotConfig, regular_session_strategy


def legacy_peak_config(config=None):
    """Explicitly exercise archived peak-policy behavior, not the installed trailing policy."""
    config = config or BotConfig()
    return replace(regular_session_strategy(config), timed_trailing_mode=False, account_price_priority=True,
                   paradox_fallback=True, fallback_after_minutes=0,
                   max_spread_percent=config.max_spread_percent, fallback_max_spread_percent=config.fallback_max_spread_percent,
                   spread_cap_enabled=config.spread_cap_enabled)

ENTRY_INDEX = 20
ENTRY_PRICE = 10.0
FIRST_MINUTE = 1000


def bars_from(closes, volumes, wick=0.0, first_minute=FIRST_MINUTE):
    bars, previous = [], closes[0]
    for offset, (close, volume) in enumerate(zip(closes, volumes)):
        bars.append(PeakBar(first_minute + offset, previous, max(previous, close) + wick, min(previous, close) - wick,
                            close, volume))
        previous = close
    return bars


def fading_top():
    """Twenty flat warm-up bars, a +6% run on rising volume, then six more rising bars on fading volume."""
    closes, volumes, price = [ENTRY_PRICE] * 20, [100_000.0] * 20, ENTRY_PRICE
    for step in range(12):
        price *= 1.005
        closes.append(price)
        volumes.append(120_000.0 + step * 15_000.0)
    for volume in (150_000, 110_000, 80_000, 60_000, 45_000, 35_000):
        price *= 1.0015
        closes.append(price)
        volumes.append(float(volume))
    return bars_from(closes, volumes, wick=0.01)


def rollover(bars, count=4, drop=0.006, volume=180_000.0):
    bars, price = list(bars), bars[-1].close
    for _ in range(count):
        lower = price * (1 - drop)
        bars.append(PeakBar(bars[-1].minute + 1, price, price + 0.005, lower - 0.005, lower, volume))
        price = lower
    return bars


def momentum():
    """A healthy run: steady volume, every close at the high, no pause."""
    closes, price = [ENTRY_PRICE] * 20, ENTRY_PRICE
    for _ in range(30):
        price *= 1.004
        closes.append(price)
    return bars_from(closes, [100_000.0] * 20 + [160_000.0] * 30)


def mirror(bar, pivot=2 * ENTRY_PRICE):
    return PeakBar(bar.minute, pivot - bar.open, pivot - bar.low, pivot - bar.high, pivot - bar.close, bar.volume)
