from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from functools import lru_cache
import json
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Iterator
from zoneinfo import ZoneInfo

from .config import REGULAR_SCAN_LEAD_MINUTES


EASTERN = ZoneInfo("America/New_York")
OPENING_WINDOW = timedelta(minutes=3)
REDUCED_WINDOW = timedelta(minutes=5)
ENTRY_WINDOW_DESCRIPTION = "from 09:30 ET; cutoff 09:33, extended to 09:35 only after an entry share-limit rejection; fallback from 09:45, mandatory from 11:00 until the closing minute"


def equity_order_session(now: datetime) -> str:
    """CORE (9:30-close), ALL (4:00-9:30 and close-20:00), NIGHT (20:00-4:00 overnight) or CLOSED."""
    now = now.astimezone(EASTERN)
    today = get_trading_session(now.date())
    if today is not None:
        if today.market_open <= now < today.market_close:
            return "CORE"
        if time(4) <= now.time() < extended_close(today):
            return "ALL"
    if overnight_session_open(now):
        return "NIGHT"
    return "CLOSED"


def extended_close(session: "TradingSession") -> time:
    """Late trading ends at 5 p.m. on early-close days, otherwise 8 p.m."""
    return time(17) if session.market_close.time() < time(16) else time(20)


def overnight_follows(day: date) -> bool:
    """True when market day `day` has a 20:00-04:00 overnight session that ends on another market day.

    Webull's overnight session runs into the next market day, so Friday, holiday-eve
    and early-close nights have none, and nights that start on a non-market day
    (e.g. Sunday) belong to no market day's 04:00-04:00 trading period.
    """
    session = get_trading_session(day)
    return (session is not None and extended_close(session) == time(20)
            and get_trading_session(day + timedelta(days=1)) is not None)


def overnight_session_open(now: datetime) -> bool:
    now = now.astimezone(EASTERN)
    if now.time() >= time(20):
        return overnight_follows(now.date())
    if now.time() < time(4):
        return overnight_follows(now.date() - timedelta(days=1))
    return False


def trading_period_day(when: date | datetime) -> date:
    """The market day whose 04:00-04:00 trading period contains `when`.

    A datetime before 04:00 Eastern belongs to the previous day's period (its
    overnight session); a plain date is already a period day.
    """
    if isinstance(when, datetime):
        moment = when.astimezone(EASTERN) if when.tzinfo is not None else when.replace(tzinfo=EASTERN)
        return moment.date() - timedelta(days=1) if moment.time() < time(4) else moment.date()
    return when


def trading_period_start(day: date) -> datetime:
    return datetime.combine(day, time(4), EASTERN)


def scan_window_open(now: datetime, lead_minutes: int = REGULAR_SCAN_LEAD_MINUTES) -> bool:
    """The pre-open scan arms `lead_minutes` before the open and runs until the closing-minute exit."""
    now = now.astimezone(EASTERN)
    session = get_trading_session(now.date())
    return session is not None and session.market_open - timedelta(minutes=lead_minutes) <= now < session.exit_time


def order_window_open(now: datetime) -> bool:
    """New orders run from the open to the closing-minute exit, using that day's real hours."""
    now = now.astimezone(EASTERN)
    session = get_trading_session(now.date())
    return session is not None and session.market_open <= now < session.exit_time


def execution_priority(now: datetime) -> bool:
    """Keep optional blocking work off the paper loop at the bell and into liquidation."""
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    return session is not None and (
        session.market_open - timedelta(minutes=1) <= local < session.market_open + REDUCED_WINDOW
        or session.exit_time - timedelta(minutes=1) <= local < session.market_close)


def opening_entry(now: datetime, *, reduced: bool = False) -> bool:
    """Only a campaign halved after a definite entry share refusal gets the longer window."""
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    duration = REDUCED_WINDOW if reduced else OPENING_WINDOW
    return session is not None and session.market_open <= local < min(session.market_open + duration, session.exit_time)


def fallback_entry(now: datetime) -> bool:
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    return session is not None and session.market_open + timedelta(minutes=15) <= local < session.exit_time


def entry_window_open(now: datetime, *, reduced: bool = False) -> bool:
    return opening_entry(now, reduced=reduced) or fallback_entry(now)


def opening_scan(now: datetime, lead_minutes: int) -> bool:
    """The decision window includes pre-open comparisons, but not late opportunities."""
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    return (session is not None and session.market_open - timedelta(minutes=lead_minutes) <= local
            < min(session.market_open + OPENING_WINDOW, session.exit_time))


def last_trading_minute(day: date) -> datetime | None:
    """Last minute of the day's extended session (19:59, or 16:59 on early-close days); the day's mover lists are final after it."""
    session = get_trading_session(day)
    if session is None:
        return None
    return datetime.combine(day, extended_close(session), EASTERN) - timedelta(minutes=1)


@dataclass(frozen=True)
class TradingSession:
    session_date: date
    market_open: datetime
    market_close: datetime

    @property
    def exit_time(self) -> datetime:
        return self.market_close - timedelta(minutes=1)


def _observed(day: date) -> date:
    if day.weekday() == 5:
        return day - timedelta(days=1)
    if day.weekday() == 6:
        return day + timedelta(days=1)
    return day


def _easter_sunday(year: int) -> date:
    # Gregorian computus (Meeus/Jones/Butcher), used for the Good Friday closure.
    century = year // 100
    remainder = year % 19
    correction = (century - (century + 8) // 25 + 1) // 3
    moon = (19 * remainder + century - century // 4 - correction + 15) % 30
    weekday = (32 + 2 * (century % 4) + 2 * ((year % 100) // 4) - moon - year % 4) % 7
    adjustment = (remainder + 11 * moon + 22 * weekday) // 451
    combined = moon + weekday - 7 * adjustment + 114
    month = combined // 31
    day = combined % 31 + 1
    return date(year, month, day)


def _new_year_holiday(year: int) -> date | None:
    day = date(year, 1, 1)
    if day.weekday() == 5:
        # 2022 was observed on December 31, 2021; 2028 had no observed date.
        if year == 2022:
            return date(2021, 12, 31)
        return None
    if day.weekday() == 6:
        return date(year, 1, 2)
    return day


@lru_cache(maxsize=32)
def _holidays(year: int) -> frozenset[date]:
    new_year = _new_year_holiday(year)
    independence = _observed(date(year, 7, 4))
    christmas = _observed(date(year, 12, 25))
    thanksgiving = _thanksgiving(year)
    memorial = date(year, 5, 31)
    memorial -= timedelta(days=(memorial.weekday() - 0) % 7)
    labor = date(year, 9, 1)
    labor += timedelta(days=(0 - labor.weekday()) % 7)
    mlk = date(year, 1, 1)
    mlk += timedelta(days=(0 - mlk.weekday()) % 7 + 14)
    presidents = date(year, 2, 1)
    presidents += timedelta(days=(0 - presidents.weekday()) % 7 + 14)
    juneteenth = _observed(date(year, 6, 19))
    good_friday = _easter_sunday(year) - timedelta(days=2)
    holidays = {
        mlk,
        presidents,
        memorial,
        independence,
        labor,
        thanksgiving,
        christmas,
        good_friday,
    }
    if new_year is not None:
        holidays.add(new_year)
    if year >= 2022:
        holidays.add(juneteenth)
    holidays.difference_update(_known_early_close_dates(year))
    if year == 2025:
        holidays.add(date(2025, 1, 9))  # NYSE national day of mourning
    return frozenset(day for day in holidays if day.year == year)


def _thanksgiving(year: int) -> date:
    first = date(year, 11, 1)
    return first + timedelta(days=(3 - first.weekday()) % 7 + 21)


def _known_early_close_dates(year: int) -> set[date]:
    """1 p.m. closes: the day after Thanksgiving, plus July 3 and December 24
    when they fall Monday-Thursday. On a Friday those dates are the observed
    Independence Day / Christmas holiday instead, so the market is closed."""
    dates = {_thanksgiving(year) + timedelta(days=1)}
    for month, day in ((7, 3), (12, 24)):
        candidate = date(year, month, day)
        if candidate.weekday() < 4:
            dates.add(candidate)
    return dates


def _exchange_calendar_path() -> Path:
    return Path.cwd() / "exchange_calendar.json"


def _load_override_calendar() -> dict[str, Any]:
    path = _exchange_calendar_path()
    if not path.exists():
        return {"closed_dates": set(), "early_close_dates": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data.get("closed_dates", []), list) or not isinstance(data.get("early_close_dates", {}), dict):
            raise ValueError("invalid calendar override shape")
        closed = {date.fromisoformat(value) for value in data.get("closed_dates", []) if isinstance(value, str)}
        early = {value: str(close).replace(".", ":") for value, close in data.get("early_close_dates", {}).items() if isinstance(value, str) and isinstance(close, str)}
        if len(closed) != len(data.get("closed_dates", [])) or len(early) != len(data.get("early_close_dates", {})):
            raise ValueError("invalid calendar override entries")
        for day, close in early.items():
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError("noncanonical early close date")
            parsed = time.fromisoformat(close)
            if parsed.tzinfo is not None or parsed.second or parsed.microsecond or not time(9, 30) < parsed <= time(16):
                raise ValueError("invalid regular-session close")
        return {"closed_dates": closed, "early_close_dates": early}
    except (OSError, ValueError, TypeError, AttributeError) as error:
        raise RuntimeError("Exchange calendar overrides unreadable; refusing to assume normal trading hours") from error


def apply_verified_closure_update(closed_dates: set[date] | None = None, early_close_dates: dict[date, time] | None = None) -> int:
    path = _exchange_calendar_path()
    current = _load_override_calendar()
    closed = set(current["closed_dates"])
    early = dict(current["early_close_dates"])
    if closed_dates:
        if any(type(day) is not date for day in closed_dates):
            raise ValueError("invalid calendar day")
        closed.update(closed_dates)
    if early_close_dates:
        for day, close_time in early_close_dates.items():
            if (type(day) is not date or type(close_time) is not time or close_time.tzinfo is not None
                    or close_time.second or close_time.microsecond or not time(9, 30) < close_time <= time(16)):
                raise ValueError("invalid calendar change")
            early[day.isoformat()] = close_time.isoformat(timespec="minutes")
    payload = {
        "closed_dates": sorted(day.isoformat() for day in closed),
        "early_close_dates": dict(sorted(early.items())),
    }
    new_entries = (
        len(set(closed_dates or set()) - set(current["closed_dates"]))
        + sum(current["early_close_dates"].get(day) != close for day, close in early.items())
    )
    if not new_entries:
        return 0
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)
    return new_entries


_replay_days: ContextVar[dict[date, TradingSession | None] | None] = ContextVar("replay_days", default=None)


@contextmanager
def replay_calendar() -> Iterator[None]:
    """Memoize repeated past session lookups only within one isolated offline run."""
    token = _replay_days.set({})
    try:
        yield
    finally:
        _replay_days.reset(token)


def get_trading_session(session_date: date) -> TradingSession | None:
    cache = _replay_days.get()
    if cache is None:
        return _trading_session(session_date)
    if session_date not in cache:
        cache[session_date] = _trading_session(session_date)
    return cache[session_date]


def _trading_session(session_date: date) -> TradingSession | None:
    if session_date.weekday() >= 5 or session_date in _holidays(session_date.year):
        return None
    calendar = _load_override_calendar()
    if session_date in calendar["closed_dates"]:
        return None
    close_text = calendar["early_close_dates"].get(session_date.isoformat())
    close = time.fromisoformat(close_text) if close_text else time(
        13 if session_date in _known_early_close_dates(session_date.year) else 16)
    return TradingSession(
        session_date,
        datetime.combine(session_date, time(9, 30), EASTERN),
        datetime.combine(session_date, close, EASTERN),
    )
