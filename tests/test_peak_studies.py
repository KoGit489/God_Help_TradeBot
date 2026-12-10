from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from god_help_tradebot.peak import BookSample, PeakAnalysis, PeakBar, PeakParams, PeakTracker, judge_peak
from god_help_tradebot.peakcontext import PeakContextService, SECTOR_ETFS, options_observation, seasonality, tape_observation
from god_help_tradebot.peakstudies import STUDIES, STUDY_RULES, clean_context, clean_peak_input, study_peak
from god_help_tradebot.schedule import EASTERN


NOW = datetime(2026, 12, 9, 11, 0, tzinfo=EASTERN)
MINUTE = int(NOW.timestamp() // 60)


def observation(values, age=0):
    return {"asof": NOW.timestamp() - age, "values": values}


def context():
    return {
        "market_breadth": observation([0.2]), "sector_strength": observation([-0.8]),
        "prior_levels": observation([110, 95, 107]),
        "trade_tape": observation([0.15]), "options_positioning": observation([110, 0.6]),
        "time_of_day": observation([0.8, 0.6, 12, 15]),
    }


def bars():
    result = []
    for index in range(45):
        price = 100 + index * 0.2 if index < 35 else 107 - (index - 35) * 0.8
        width = 0.15 if index < 35 else 1.0
        result.append(PeakBar(MINUTE - 45 + index, price, price + width, price - width, price, 1000))
    return result


def test_all_studies_are_computed_with_dated_inputs_and_bounded_grouped_evidence():
    series = bars()
    book = [BookSample(101.9, 102, 1000, 1000)] * 6 + [BookSample(101, 102, 100, 1000)]
    reading = study_peak(direction="long", price=101, extreme=110, bars=series, book=book,
                         session_start_minute=series[0].minute, context=context(), now=NOW.timestamp())
    assert not reading.missing
    assert set(reading.signals) == set(STUDIES)
    assert 0 < reading.points <= 8
    assert reading.signals["market_breadth"] > 0 and reading.signals["sector_strength"] > 0
    assert reading.signals["trade_tape"] > 0 and reading.signals["options_positioning"] > 0
    assert reading.signals["prior_levels"] > 0 and reading.signals["opening_range"] > 0
    assert reading.signals["liquidity"] > 0 and reading.signals["volatility"] > 0
    assert reading.signals["time_of_day"] > 0 and reading.signals["ema_9_21"] > 0
    assert reading.values["ema9"] < reading.values["ema21"]


def test_context_missing_future_and_stale_are_not_neutral_observations():
    supplied = context()
    supplied["trade_tape"] = observation([0.1], age=61)
    supplied["sector_strength"] = observation([-1], age=-1)
    supplied["market_breadth"] = observation([float("nan")])
    supplied["prior_levels"] = observation([100, 105, 102])
    clean = clean_context(supplied, NOW.timestamp())
    assert set(clean) == {"options_positioning", "time_of_day"}
    missing = study_peak(direction="long", price=100, extreme=110, bars=(), context={}, now=NOW.timestamp())
    assert missing.missing == STUDIES and missing.points == 0


def test_supplemental_evidence_cannot_arm_exit_add_votes_or_make_a_decisive_exit():
    raw = PeakAnalysis("long", run_percent=5, evaluated=True, available=100, technical=60,
                       breadth=2, study_points=8)
    assert not judge_peak(raw).signal and judge_peak(raw).score == 60
    qualified = judge_peak(replace(raw, breadth=3))
    assert qualified.signal and not qualified.decisive and qualified.technical_score == 60
    assert not judge_peak(replace(raw, breadth=3, run_percent=1.61)).armed


def test_directional_context_reverses_for_short_and_options_does_not_guess_dealer_sign():
    long = study_peak(direction="long", price=100, extreme=110, bars=(), context=context(), now=NOW.timestamp())
    short = study_peak(direction="short", price=100, extreme=90, bars=(), context=context(), now=NOW.timestamp())
    for key in ("market_breadth", "sector_strength", "trade_tape"):
        assert short.signals[key] == pytest.approx(-long.signals[key])
    assert short.signals["options_positioning"] == 0  # the concentration is at 110, not the short's low


def test_future_bars_never_change_the_tracker_or_completed_bar_studies():
    series = bars()
    future = PeakBar(MINUTE + 1, 100, 1000, 90, 999, 10000)
    first, second = PeakTracker("long", 100, MINUTE - 45), PeakTracker("long", 100, MINUTE - 45)
    left = first.update(price=101, bars=series, now=NOW.timestamp())
    right = second.update(price=101, bars=series + [future], now=NOW.timestamp())
    assert left == right and first.extreme == second.extreme
    # A clipped opening window cannot pretend to be the session's opening range.
    clipped = study_peak(direction="long", price=101, extreme=110, bars=series[5:],
                         session_start_minute=series[0].minute, now=NOW.timestamp())
    assert "opening_range" in clipped.missing and "vwap_extension" in clipped.missing


def test_tape_requires_actual_fresh_classified_trades_not_delayed_prints():
    payload = [{"time": NOW.isoformat(), "side": "BUY", "volume": "30"},
               {"time": (NOW - timedelta(seconds=30)).isoformat(), "side": "SELL", "volume": "70"},
               {"time": (NOW - timedelta(minutes=15)).isoformat(), "side": "BUY", "volume": "90000"},
               {"time": (NOW + timedelta(seconds=1)).isoformat(), "side": "BUY", "volume": "90000"}]
    assert tape_observation(payload, NOW)["values"] == [0.3]
    with pytest.raises(ValueError, match="fresh"):
        tape_observation(payload[2:], NOW)


def test_options_concentration_uses_positive_observed_gamma_times_oi_and_rejects_stale_data():
    rows = [{"symbol": str(i), "quote_time": NOW.isoformat(), "strike_price": 100 + i,
             "gamma": "0.1", "open_interest": str(10 * (i + 1))} for i in range(3)]
    observed = options_observation(rows, NOW, {"0", "1", "2"})
    assert observed["values"] == [102, 0.5]
    with pytest.raises(ValueError, match="three strikes"):
        options_observation(rows, NOW + timedelta(minutes=11), {"0", "1", "2"})


def test_time_of_day_uses_only_prior_sessions_and_requires_both_direction_samples():
    rows = []
    day = NOW.date() - timedelta(days=60)
    from god_help_tradebot.schedule import get_trading_session
    index = 0
    while day < NOW.date():
        if get_trading_session(day):
            side = 1 if index % 2 else -1
            for minute, close in ((45, 100), (60, 100 + side), (75, 100)):
                stamp = datetime.combine(day, NOW.timetz()).replace(hour=10, minute=0) + timedelta(minutes=minute)
                rows.append(SimpleNamespace(time=stamp.isoformat(), close=close))
            index += 1
        day += timedelta(days=1)
    result = seasonality(rows, NOW)
    assert result[660][:2] == [1.0, 1.0] and min(result[660][2:]) >= 10
    future = SimpleNamespace(time=(NOW + timedelta(days=1)).isoformat(), close=100000)
    assert seasonality(rows + [future], NOW) == result
    assert not seasonality(rows[:9], NOW)


def test_collector_is_nonblocking_caches_and_reports_failures_without_error_payloads(caplog):
    import threading

    entered, release = threading.Event(), threading.Event()
    class Market:
        calls = 0
        def get_snapshot(self, *args):
            self.calls += 1
            entered.set()
            release.wait(2)
            raise RuntimeError("secret-like provider payload must not be logged")

    market = Market()
    service = PeakContextService(SimpleNamespace(market_data=market))
    try:
        assert service.snapshot("AVGO", NOW, 313) == {}
        assert entered.wait(2)
        assert service.snapshot("AVGO", NOW + timedelta(seconds=5), 314) == {}
        assert market.calls == 1
    finally:
        release.set()
        service.close()
    assert not service._thread.is_alive()
    assert "[peak_context_wait] AVGO:" in caplog.text
    assert "secret-like" not in caplog.text


def test_sector_breadth_is_fixed_universe_and_an_unknown_sector_stays_absent():
    rows = [{"symbol": symbol, "price": "99", "open": "100", "last_trade_time": NOW.isoformat()}
            for symbol in (*SECTOR_ETFS, "SPY", "SMH")]
    market = SimpleNamespace(get_snapshot=lambda *args: SimpleNamespace(status_code=200, json=lambda: rows))
    service = PeakContextService(SimpleNamespace(market_data=market))
    observed = service._market("AVGO", NOW)
    assert observed["market_breadth"]["values"] == [0.0]
    assert observed["sector_strength"]["values"] == [0.0]
    assert "sector_strength" not in service._market("UNKNOWN", NOW)
    assert clean_context(observed, NOW.timestamp() + 91) == {}


def test_peak_input_validation_refuses_future_bars_and_incompatible_rules():
    row = {"rules": STUDY_RULES, "asof": NOW.timestamp(), "context": context(),
           "bars": [[MINUTE - 1, 100, 101, 99, 100, 500]],
           "news": {"direction": "long", "pressure": 0, "freshness": 0}}
    assert clean_peak_input(row, NOW.timestamp()) == row
    assert clean_peak_input({**row, "rules": "old"}, NOW.timestamp()) is None
    assert clean_peak_input({**row, "bars": [[MINUTE, 100, 101, 99, 100, 500]]}, NOW.timestamp()) is None


def test_collector_successfully_combines_sdk_sources_and_bounds_expensive_requests():
    from collections import Counter
    import recorded_days as rd

    calls = Counter()
    clock = [NOW]
    history = []
    for index, day in enumerate(rd.trading_days(24, before=NOW.date())):
        side = 1 if index % 2 else -1
        for minute, price in ((-15, 100), (0, 100 + side), (15, 100)):
            at = rd.at(day, "11:00:00") + timedelta(minutes=minute)
            history.append({"time": at.isoformat(), "open": price, "high": price + 1,
                            "low": price - 1, "close": price, "volume": 500})

    def response(payload):
        return SimpleNamespace(status_code=200, json=lambda: payload)

    class Market:
        def get_snapshot(self, symbols, category):
            assert category == "US_ETF"
            calls["market"] += 1
            return response([{"symbol": symbol, "price": "99", "open": "100",
                              "last_trade_time": clock[0].isoformat()} for symbol in symbols])

        def get_tick(self, symbol, category, **kwargs):
            calls["tape"] += 1
            assert symbol == "AVGO" and category == "US_STOCK" and kwargs["count"] == "200"
            return response([{"time": clock[0].isoformat(), "side": "SELL", "volume": 100}])

        def get_batch_history_bar(self, symbols, category, span, **kwargs):
            calls[span] += 1
            assert symbols == ["AVGO"] and category == "US_STOCK"
            if span == "D":
                rows = [{"time": day, "open": 100, "high": high, "low": 90, "close": 101, "volume": 1000}
                        for day, high in (("2026-12-09T00:00:00Z", 999), ("2026-12-08T00:00:00Z", 110))]
            else:
                assert span == "M5" and kwargs["count"] == 1200
                rows = [row for row in reversed(history)
                        if datetime.fromisoformat(row["time"]).timestamp() * 1000 <= kwargs["end_time"]]
            return response({"result": [{"symbol": "AVGO", "result": rows}]})

    codes = [f"AVGO261211C{strike:08d}" for strike in range(95000, 105001, 500)]
    def contracts(**kwargs):
        calls["contracts"] += 1
        assert kwargs["underlying_symbols"] == "AVGO"
        return response({"data": [{"symbol": code} for code in
                                 codes + ["AVGO261211C00080000", "AVGO270115C00100000"]]})

    def options(symbols, category):
        calls["options"] += 1
        assert category == "US_OPTION" and len(symbols) == 20 and set(symbols) <= set(codes)
        return response([{"symbol": code, "strike_price": int(code[-8:]) / 1000,
                          "open_interest": 100, "gamma": 0.1, "quote_time": clock[0].isoformat()}
                         for code in symbols])

    service = PeakContextService(SimpleNamespace(
        market_data=Market(), instrument=SimpleNamespace(list_option_contracts=contracts),
        option_market_data=SimpleNamespace(get_option_snapshot=options)))
    service._refresh("AVGO", NOW, 100)
    observed = clean_context(service._context, NOW.timestamp())
    assert set(observed) == set(context())
    assert observed["prior_levels"]["values"] == [110, 90, 101]  # not today's incomplete D bar
    assert observed["time_of_day"]["values"] == [1, 1, 12, 12]
    clock[0] += timedelta(minutes=1)
    service._refresh("AVGO", clock[0], 100)
    assert calls == {"market": 2, "tape": 2, "D": 1, "M5": 2, "contracts": 1, "options": 1}
    service.close()


def test_failed_daily_context_retries_hourly_without_discarding_other_sources(monkeypatch):
    service = PeakContextService(SimpleNamespace())
    attempts = []
    def prior(symbol, now):
        attempts.append(now)
        if len(attempts) == 1:
            raise ValueError("temporarily unavailable")
        return observation([110, 90, 100])
    monkeypatch.setattr(service, "_prior", prior)
    monkeypatch.setattr(service, "_history", lambda *args: {660: [0.8, 0.6, 12, 15]})
    service._refresh("AVGO", NOW, 100)
    service._refresh("AVGO", NOW + timedelta(minutes=1), 100)
    assert len(attempts) == 1 and "prior_levels" not in service._context
    service._refresh("AVGO", NOW + timedelta(hours=1), 100)
    assert len(attempts) == 2 and service._context["prior_levels"]["values"] == [110, 90, 100]
    service.close()
