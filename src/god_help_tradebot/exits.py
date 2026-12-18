"""Fixed per-fill broker brackets and end-of-session liquidation for both tiers."""

from decimal import Decimal
from datetime import datetime, timedelta

from .schedule import EASTERN, get_trading_session

BRACKET_RULES = "dual-bracket-30-10-3-2-v2"
FALLBACK_STOP = Decimal("0.02")
FALLBACK_TARGET = Decimal("0.03")
MAX_QUOTE_AGE_SECONDS = 30


def exit_fractions(config, fallback: bool = False) -> tuple[Decimal, Decimal]:
    """Return stop and target fractions shared by placement, recovery and replay."""
    if config.timed_trailing_mode and fallback:
        return FALLBACK_STOP, FALLBACK_TARGET
    return Decimal(str(config.stop_pct)), Decimal(str(config.target_pct))


def core_seconds_between(start: datetime, end: datetime) -> float:
    start, end = start.astimezone(EASTERN), end.astimezone(EASTERN)
    day, seconds = start.date(), 0.0
    while day <= end.date():
        session = get_trading_session(day)
        if session is not None:
            seconds += max(0.0, (min(end, session.market_close) - max(start, session.market_open)).total_seconds())
        day += timedelta(days=1)
    return seconds
