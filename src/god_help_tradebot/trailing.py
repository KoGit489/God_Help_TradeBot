"""Fixed, regular-hours trailing policy shared by the monitor and research."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

from .paper import Quote
from .schedule import EASTERN, get_trading_session

TRAILING_RULES = "adaptive-open-ten-am-one-percent-v4"
TRAIL_FRACTION = Decimal("0.01")
ACTIVATION_TIME = time(10)
MAX_QUOTE_AGE_SECONDS = 30


def activation_due(now: datetime, opened_day: str | None) -> bool:
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    if session is None or not session.market_open <= local < session.market_close:
        return False
    return local.time() >= ACTIVATION_TIME or (
        opened_day is not None and date.fromisoformat(opened_day) < local.date()
    )


def observed_price(quote: Quote | None, now: datetime) -> Decimal | None:
    if quote is None or quote.asof is None or quote.asof.tzinfo is None:
        return None
    if not 0 <= (now - quote.asof).total_seconds() <= MAX_QUOTE_AGE_SECONDS:
        return None
    if any(not value.is_finite() or value <= 0 for value in (quote.last, quote.bid, quote.ask)):
        return None
    return quote.last if quote.bid <= quote.ask else None


def tightened_stop(extreme: Decimal, previous: Decimal, *, short: bool) -> Decimal:
    raw = extreme * (1 + TRAIL_FRACTION if short else 1 - TRAIL_FRACTION)
    tick = Decimal("0.01") if raw >= 1 else Decimal("0.0001")
    stop = raw.quantize(tick, rounding=ROUND_FLOOR if short else ROUND_CEILING)
    return min(previous, stop) if short else max(previous, stop)


def core_seconds_between(start: datetime, end: datetime) -> float:
    start, end = start.astimezone(EASTERN), end.astimezone(EASTERN)
    day, seconds = start.date(), 0.0
    while day <= end.date():
        session = get_trading_session(day)
        if session is not None:
            seconds += max(0.0, (min(end, session.market_close) - max(start, session.market_open)).total_seconds())
        day += timedelta(days=1)
    return seconds
