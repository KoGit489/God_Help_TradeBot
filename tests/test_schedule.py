from datetime import date, datetime, time
import pytest

from god_help_tradebot.schedule import EASTERN, apply_verified_closure_update, get_trading_session


def test_weekday_session_has_one_minute_exit_buffer() -> None:
    session = get_trading_session(date(2026, 9, 28))

    assert session is not None
    assert session.market_open == datetime(2026, 9, 28, 9, 30, tzinfo=EASTERN)
    assert session.exit_time.time() == time(15, 59)


def test_holiday_is_not_tradable() -> None:
    assert get_trading_session(date(2026, 12, 25)) is None


def test_replay_calendar_is_isolated_and_does_not_cache_live_sessions(tmp_path, monkeypatch):
    from contextvars import Context
    from god_help_tradebot.schedule import replay_calendar

    monkeypatch.chdir(tmp_path)
    day = date(2026, 12, 29)
    with pytest.raises(RuntimeError, match="failed replay"):
        with replay_calendar():
            original = get_trading_session(day)
            apply_verified_closure_update(early_close_dates={day: time(13)})
            assert get_trading_session(day) is original
            assert Context().run(get_trading_session, day).market_close.time() == time(13)
            raise RuntimeError("failed replay")
    assert get_trading_session(day).market_close.time() == time(13)
    with replay_calendar():
        assert get_trading_session(day).market_close.time() == time(13)
    apply_verified_closure_update(closed_dates={day})
    assert get_trading_session(day) is None


def test_observed_new_year_edges() -> None:
    assert get_trading_session(date(2027, 12, 31)) is not None
    assert get_trading_session(date(2028, 1, 1)) is None


def test_verified_override_persists_and_controls_session(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    applied = apply_verified_closure_update(
        closed_dates={date(2026, 12, 28)},
        early_close_dates={date(2026, 12, 29): time(13)},
    )
    assert applied == 2
    assert get_trading_session(date(2026, 12, 28)) is None
    session = get_trading_session(date(2026, 12, 29))
    assert session is not None
    assert session.market_close.time() == time(13)


def test_friday_observed_independence_and_christmas_are_closed() -> None:
    # NYSE: Friday July 3, 2026 and Friday Dec 24, 2027 are observed holidays.
    assert get_trading_session(date(2026, 7, 3)) is None
    assert get_trading_session(date(2027, 12, 24)) is None
    assert get_trading_session(date(2026, 7, 2)).market_close.time() == time(16)
    assert get_trading_session(date(2027, 12, 23)).market_close.time() == time(16)


def test_weekday_eves_of_independence_and_christmas_close_early() -> None:
    assert get_trading_session(date(2028, 7, 3)).market_close.time() == time(13)
    assert get_trading_session(date(2026, 12, 24)).market_close.time() == time(13)


def test_black_friday_follows_thanksgiving_every_year() -> None:
    # Thanksgiving 2030 is Nov 28, so the early close is Nov 29, not Nov 22.
    assert get_trading_session(date(2030, 11, 28)) is None
    assert get_trading_session(date(2030, 11, 29)).market_close.time() == time(13)
    assert get_trading_session(date(2030, 11, 22)).market_close.time() == time(16)


def test_known_early_close_has_1259_exit() -> None:
    session = get_trading_session(date(2026, 11, 27))

    assert session is not None
    assert session.market_close.time() == time(13)
    assert session.exit_time.time() == time(12, 59)


def test_verified_full_closure_supersedes_scheduled_early_close(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    day = date(2026, 12, 24)
    apply_verified_closure_update(closed_dates={day})
    assert get_trading_session(day) is None


@pytest.mark.parametrize("good_friday", [
    "2021-04-02", "2022-04-15", "2023-04-07", "2024-03-29", "2025-04-18",
    "2026-04-03", "2027-03-26", "2028-04-14", "2029-03-30", "2030-04-19",
])
def test_good_friday_closures_match_gregorian_dates(good_friday):
    from datetime import timedelta
    day = date.fromisoformat(good_friday)
    assert get_trading_session(day) is None
    assert get_trading_session(day - timedelta(days=1)) is not None
    assert get_trading_session(day + timedelta(days=3)) is not None


def test_historical_juneteenth_begins_in_2022():
    assert get_trading_session(date(2021, 6, 18)) is not None
    assert get_trading_session(date(2022, 6, 20)) is None


@pytest.mark.parametrize("stamp, scanning, ordering", [
    ("2026-03-06T13:59:59+00:00", False, False),  # EST
    ("2026-03-06T14:00:00+00:00", True, False),
    ("2026-03-06T14:29:59+00:00", True, False),
    ("2026-03-06T14:30:00+00:00", True, True),
    ("2026-03-06T20:58:59+00:00", True, True),
    ("2026-03-06T20:59:00+00:00", False, False),  # 15:59 ET: the closing minute is the flatten's
    ("2026-03-09T12:59:59+00:00", False, False),  # EDT
    ("2026-03-09T13:00:00+00:00", True, False),
    ("2026-03-09T13:30:00+00:00", True, True),
    ("2026-03-09T19:58:59+00:00", True, True),
    ("2026-03-09T19:59:00+00:00", False, False),
    ("2026-11-02T13:59:59+00:00", False, False),  # back on EST after the fall transition
    ("2026-11-02T14:00:00+00:00", True, False),
    ("2026-11-02T14:30:00+00:00", True, True),
    ("2026-11-02T20:59:00+00:00", False, False),
    ("2026-11-27T17:58:59+00:00", True, True),    # day-after-Thanksgiving early close: 12:58:59 ET
    ("2026-11-27T17:59:00+00:00", False, False),  # 12:59 ET is its closing minute
    ("2026-04-03T14:30:00+00:00", False, False),  # Good Friday
    ("2026-11-26T14:30:00+00:00", False, False),  # Thanksgiving
    ("2026-11-28T15:00:00+00:00", False, False),  # Saturday
])
def test_scan_and_order_windows_follow_dst_holidays_and_early_closes(stamp, scanning, ordering):
    from god_help_tradebot.schedule import order_window_open, scan_window_open

    moment = datetime.fromisoformat(stamp)
    assert scan_window_open(moment) is scanning
    assert order_window_open(moment) is ordering


def test_scan_lead_is_configurable_and_never_reaches_the_prior_session():
    from god_help_tradebot.schedule import scan_window_open

    assert scan_window_open(datetime(2026, 11, 30, 9, 20, tzinfo=EASTERN), lead_minutes=10)
    assert not scan_window_open(datetime(2026, 11, 30, 9, 19, 59, tzinfo=EASTERN), lead_minutes=10)
    assert not scan_window_open(datetime(2026, 11, 28, 9, 25, tzinfo=EASTERN))  # a Saturday has no session to scan for


@pytest.mark.parametrize("day, expected", [
    (date(2026, 11, 30), datetime(2026, 11, 30, 19, 59, tzinfo=EASTERN)),
    (date(2026, 11, 27), datetime(2026, 11, 27, 16, 59, tzinfo=EASTERN)),  # early close: late trading ends at 17:00
    (date(2026, 11, 26), None),
    (date(2026, 11, 28), None),
])
def test_last_trading_minute_uses_the_real_extended_close(day, expected):
    from god_help_tradebot.schedule import last_trading_minute

    assert last_trading_minute(day) == expected


def test_bad_calendar_override_fails_closed(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "exchange_calendar.json").write_text('{"early_close_dates":{"2026-11-30":"invalid"}}')
    with pytest.raises(RuntimeError, match="refusing to assume normal trading hours"):
        get_trading_session(date(2026, 11, 30))
