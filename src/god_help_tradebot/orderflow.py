import math
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .peak import PeakBar
from .schedule import EASTERN, get_trading_session, trading_period_start


def market_time(value: Any) -> datetime | None:
    try:
        if isinstance(value, (int, float)) or str(value).isdigit():
            number = float(value)
            if number > 100_000_000_000:
                number /= 1000
            return datetime.fromtimestamp(number, EASTERN)
        timestamp = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return timestamp.astimezone(EASTERN) if timestamp.tzinfo is not None else None
    except (ValueError, TypeError, OverflowError, OSError):
        return None


def depth_quote_time(row: dict[str, Any]) -> datetime | None:
    if "quote_time" in row:
        return market_time(row["quote_time"])
    basic = row.get("basic")
    return market_time(row.get("time") or row.get("timestamp") or (basic.get("timestamp") if isinstance(basic, dict) else None))


def records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, dict):
        for key in ("result", "data"):
            if key in payload:
                return records(payload[key])
        return [payload]
    if isinstance(payload, list):
        return [record for item in payload for record in records(item)]
    return []


ORDERFLOW_WINDOW = timedelta(seconds=60)
# Webull's tick feed arrives ~15 minutes delayed; older prints no longer describe the tape.
ORDERFLOW_MAX_AGE = timedelta(minutes=20)


def orderflow_score(broker: Any, symbol: str, now: datetime | None = None) -> float | None:
    """Buy share of the 60 s of prints ending at the newest same-day print (None if stale/unknown)."""
    now = now or datetime.now(EASTERN)
    try:
        response = broker.session.data_client.market_data.get_tick(
            symbol, US_STOCK_CATEGORY, count="200", trading_sessions=["PRE", "RTH", "ATH", "OVN"],
        )
        if response.status_code != 200:
            if response.status_code == 429:
                raise RuntimeError("HTTP Status: 429; orderflow rate limited")
            return None
        prints = []
        for row in records(response.json()):
            timestamp = market_time(row.get("time"))
            if timestamp is None or timestamp > now + timedelta(seconds=5):
                continue
            prints.append((timestamp, row))
        if not prints:
            return None
        newest = max(timestamp for timestamp, _ in prints)
        if now - newest > ORDERFLOW_MAX_AGE or newest.astimezone(EASTERN).date() != now.astimezone(EASTERN).date():
            return None
        buy = Decimal("0")
        sell = Decimal("0")
        for timestamp, row in prints:
            if not timedelta(0) <= newest - timestamp <= ORDERFLOW_WINDOW:
                continue
            size = Decimal(str(row.get("volume", 0)))
            if not size.is_finite() or size <= 0:
                continue
            side = str(row.get("side", "")).upper()
            if side in ("BUY", "B", "G", "NB"):
                buy += size
            elif side in ("SELL", "S", "L", "NS"):
                sell += size
        return float(buy / (buy + sell)) if buy + sell > 0 else None
    except Exception as error:
        if is_rate_limit_error(error):
            raise
        return None


class MinuteExtremes(NamedTuple):
    high: Decimal
    low: Decimal
    high_at: datetime
    low_at: datetime


def full_day_extremes(broker: Any, symbol: str, day: date, since: datetime | None = None) -> tuple[Decimal, Decimal] | None:
    observed = minute_extremes(broker, symbol, day, since)
    return (observed.high, observed.low) if observed else None


def minute_extremes(broker: Any, symbol: str, day: date, since: datetime | None = None) -> MinuteExtremes | None:
    """High and low from `since` (default: the 04:00 period start) to before the final minute, not after-hours prices."""
    from .patterns import bars_from_response

    session = get_trading_session(day)
    if session is None:
        return None
    start = trading_period_start(day)
    if since is not None:
        start = max(start, since.astimezone(EASTERN).replace(second=0, microsecond=0))
    end = session.exit_time
    cursor = int(end.timestamp() * 1000) - 1
    valid = {}
    covered = False
    for _ in range(4):
        response = broker.session.data_client.market_data.get_batch_history_bar(
            [symbol], US_STOCK_CATEGORY, "M1", count=1200, real_time_required=True,
            trading_sessions=["PRE", "RTH"], end_time=cursor,
        )
        if response.status_code != 200:
            if response.status_code == 429:
                raise RuntimeError("HTTP Status: 429; historical data rate limited")
            return None
        payload = response.json()
        if isinstance(payload, dict) and (payload.get("partial") is True or payload.get("complete") is False):
            return None
        series = payload.get("result", []) if isinstance(payload, dict) else []
        if isinstance(series, list) and any(isinstance(item, dict) and item.get("symbol") and item["symbol"].upper() != symbol.upper() for item in series):
            return None
        bars = bars_from_response(payload)
        if not bars:
            covered = True
            break
        stamps = []
        for bar in bars:
            stamp = market_time(bar.time)
            if stamp is None or int(stamp.timestamp() * 1000) > cursor:
                return None
            if not Decimal(str(bar.volume)).is_finite() or bar.volume < 0:
                return None
            stamps.append(stamp)
            if start <= stamp < end and bar.volume > 0:
                if any(not Decimal(str(value)).is_finite() or value <= 0 for value in (bar.high, bar.low)) or bar.low > bar.high:
                    return None
                valid[stamp] = bar
        earliest = min(stamps)
        if earliest <= start:
            covered = True
            break
        next_cursor = int(earliest.timestamp() * 1000) - 1
        if next_cursor >= cursor:
            return None
        cursor = next_cursor
    if not covered or not valid:
        return None
    high_at = min(valid, key=lambda stamp: (-valid[stamp].high, stamp))
    low_at = min(valid, key=lambda stamp: (valid[stamp].low, stamp))
    return MinuteExtremes(Decimal(str(valid[high_at].high)), Decimal(str(valid[low_at].low)), high_at, low_at)


# One request reaches back over the whole regular session (390 minutes) plus the opening warm-up.
RECENT_BAR_COUNT = 400


def recent_minute_bars(broker: Any, symbol: str, now: datetime | None = None) -> list[PeakBar] | None:
    """Completed one-minute bars of the current period, oldest first, for the live peak detector.

    One request ends before the minute in progress, so a bar that is still forming never reaches the detector.
    Pre-market bars are kept as indicator warm-up for early entries. Minutes without trades, malformed bars and
    duplicates are dropped. Returns None when the payload is partial, belongs to another symbol or the request
    fails; a rate limit is re-raised so the caller decides how to back off.
    """
    from .patterns import bars_from_response

    current = (now or datetime.now(EASTERN)).astimezone(EASTERN).replace(second=0, microsecond=0)
    if get_trading_session(current.date()) is None:
        return None
    start = trading_period_start(current.date())
    cursor = int(current.timestamp() * 1000) - 1
    try:
        response = broker.session.data_client.market_data.get_batch_history_bar(
            [symbol], US_STOCK_CATEGORY, "M1", count=RECENT_BAR_COUNT, real_time_required=True,
            trading_sessions=["PRE", "RTH"], end_time=cursor,
        )
        if response.status_code != 200:
            if response.status_code == 429:
                raise RuntimeError("HTTP Status: 429; historical data rate limited")
            return None
        payload = response.json()
        if isinstance(payload, dict) and (payload.get("partial") is True or payload.get("complete") is False):
            return None
        series = payload.get("result", []) if isinstance(payload, dict) else []
        if isinstance(series, list) and any(
            isinstance(item, dict) and item.get("symbol") and str(item["symbol"]).upper() != symbol.upper()
            for item in series
        ):
            return None
        bars: dict[int, PeakBar] = {}
        for bar in bars_from_response(payload):
            stamp = market_time(bar.time)
            if stamp is None or not start <= stamp < current:
                continue
            values = (bar.open, bar.high, bar.low, bar.close)
            if (any(not math.isfinite(value) or value <= 0 for value in values) or not math.isfinite(bar.volume)
                    or bar.volume <= 0 or bar.low > bar.high or not bar.low <= bar.open <= bar.high
                    or not bar.low <= bar.close <= bar.high):
                continue
            minute = int(stamp.timestamp() // 60)
            bars[minute] = PeakBar(minute, bar.open, bar.high, bar.low, bar.close, bar.volume)
        return [bars[minute] for minute in sorted(bars)]
    except Exception as error:
        if is_rate_limit_error(error):
            raise
        return None