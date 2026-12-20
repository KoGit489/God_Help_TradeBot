"""A quote headline must not disable daily trading or delay a closing exit."""
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
import json
import pytest
from god_help_tradebot import news, schedule as cal


def notices(monkeypatch, *items):
    feed = [{"title": title, "source": "official nyse", "url": url} for title, url in items]
    monkeypatch.setattr(news, "_MARKET_CLOSURE_CACHE", {})
    monkeypatch.setattr(news.requests, "get", lambda *a, **kw: SimpleNamespace(
        raise_for_status=lambda: None, json=lambda: {"feed": feed}))
    return news.fetch_exchange_closure_notices(api_key="TEST")


@pytest.mark.parametrize("url", [
    "https://example.org/nyse.com", "https://nyse.com.example.org/", "https://fakenasdaq.com",
    "https://www.nyse.com@example.org/", "http://www.nyse.com", "https://[oops", "",
])
def test_exchange_name_is_not_provenance(monkeypatch, url):
    assert not notices(monkeypatch, ("NYSE will be closed on 2027-01-11", url))


@pytest.mark.parametrize("headline", [
    "Nasdaq closed higher on 2027-01-11",
    "Nasdaq closed 1.5% lower on January 11, 2027",
    "NYSE will close early on 2027-01-11",
    "NYSE will close early at 19:00 p.m. on 2027-01-11",
    "NYSE will close early at 2 p.m. PT on 2027-01-11",
    "NYSE will close early at 9:30 a.m. on 2027-01-11",
    "NYSE will be closed on 2027-01-11 if the storm hits",
    "NYSE will not be closed on 2027-01-11",
    "On 2027-01-11 NYSE will be closed on January 12, 2027",
    "NYSE will be closed on February 29, 2027",
])
def test_ambiguous_notice_cannot_become_a_full_closure(monkeypatch, headline):
    assert not notices(monkeypatch, (headline, "https://www.nasdaq.com/news"))


def test_conflicting_notices_are_not_resolved_by_feed_order(monkeypatch):
    url = "https://www.nyse.com/notices"
    early = ("NYSE will close early at 1 pm on 2027-01-11", url)
    full = ("NYSE will be closed on 2027-01-11", url)
    assert not notices(monkeypatch, full, early)
    assert not notices(monkeypatch, early, full)
    assert notices(monkeypatch, early, early)[0].early_close == time(13)


def test_published_sessions_2026_to_2028_and_historical_mourning_day(tmp_path, monkeypatch):
    # NYSE calendar at https://www.nyse.com/trade/hours-calendars
    monkeypatch.chdir(tmp_path)
    assert cal.get_trading_session(date(2025, 1, 9)) is None
    for year, closed, short in [
        (2026, "0101 0119 0216 0403 0525 0619 0703 0907 1126 1225", "1127 1224"),
        (2027, "0101 0118 0215 0326 0531 0618 0705 0906 1125 1224", "1126"),
        (2028, "0117 0221 0414 0529 0619 0704 0904 1123 1225", "0703 1124"),
    ]:
        day = date(year, 1, 1)
        while day.year == year:
            session = cal.get_trading_session(day)
            mmdd = day.strftime("%m%d")
            if day.weekday() >= 5 or mmdd in closed.split():
                assert session is None, day
            else:
                assert session.market_close.time() == time(13 if mmdd in short.split() else 16), day
                assert cal.order_window_open(session.exit_time - timedelta(microseconds=1))
                assert not cal.order_window_open(session.exit_time)
                assert not cal.entry_window_open(session.exit_time)
            day += timedelta(days=1)


def test_calendar_correction_is_idempotent_and_cannot_poison_existing_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    day = date(2027, 1, 11)
    assert cal.apply_verified_closure_update(early_close_dates={day: time(13)}) == 1
    assert cal.apply_verified_closure_update(early_close_dates={day: time(13)}) == 0
    assert cal.apply_verified_closure_update(early_close_dates={day: time(9, 32)}) == 1
    path = tmp_path / "exchange_calendar.json"
    before = path.read_bytes()
    with pytest.raises(ValueError):
        cal.apply_verified_closure_update(early_close_dates={day: time(23)})
    assert path.read_bytes() == before
    cutoff = datetime.combine(day, time(9, 31), cal.EASTERN)
    assert not cal.opening_entry(cutoff, reduced=True)
    assert not cal.opening_scan(cutoff, 30)
    path.write_text(json.dumps({"early_close_dates": {"20270111": "13:00"}}))
    with pytest.raises(RuntimeError):
        cal.get_trading_session(day)
