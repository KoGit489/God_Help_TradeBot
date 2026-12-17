"""Fixed regular-hours exit policy shared by the monitor and research.

Main picks: one broker-held bracket per filled chunk, a +30% take-profit and a 10% stop-loss, both
priced from that chunk's own fills and never repriced. The first leg to execute ends the trade: the
remaining legs are cancelled and any remainder is sold at market. Fallback picks carry no stop and no
target. Anything still open is sold at market in the closing minute.
"""

from datetime import datetime, timedelta

from .schedule import EASTERN, get_trading_session

BRACKET_RULES = "broker-bracket-30-target-10-stop-weakest-fallback-v1"
MAX_QUOTE_AGE_SECONDS = 30


def core_seconds_between(start: datetime, end: datetime) -> float:
    start, end = start.astimezone(EASTERN), end.astimezone(EASTERN)
    day, seconds = start.date(), 0.0
    while day <= end.date():
        session = get_trading_session(day)
        if session is not None:
            seconds += max(0.0, (min(end, session.market_close) - max(start, session.market_open)).total_seconds())
        day += timedelta(days=1)
    return seconds
