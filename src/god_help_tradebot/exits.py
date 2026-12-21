"""Fixed per-fill broker brackets and end-of-session liquidation for both tiers."""

from collections.abc import Iterable
from datetime import datetime, timedelta
from decimal import Decimal

from .paper import Quote
from .schedule import EASTERN, get_trading_session

BRACKET_RULES = "dual-bracket-30-10-4-2-v4"
FALLBACK_STOP = Decimal("0.02")
FALLBACK_TARGET = Decimal("0.04")
MAX_QUOTE_AGE_SECONDS = 30


def allocation_boundary(quote: Quote, short: bool, stops: Iterable[Decimal],
                        targets: Iterable[Decimal]) -> str | None:
    """Veto more exposure at any existing exit price. This never infers an actual fill.

    Use the side at which the existing position could exit, plus a genuine print
    if available. A midpoint derived from Webull depth is not a trade.
    """
    observations = [quote.ask if short else quote.bid]
    if quote.reference_price_basis == "observed_trade" and quote.last.is_finite() and quote.last > 0:
        observations.append(quote.last)
    if any((value >= price if short else value <= price) for price in stops for value in observations):
        return "stop"
    if any((value <= price if short else value >= price) for price in targets for value in observations):
        return "target"
    return None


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
