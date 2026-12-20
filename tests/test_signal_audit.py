"""Malformed feeds cannot earn extra evidence, reverse direction or weaken a gate."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from god_help_tradebot import news, patterns, worldnews
from god_help_tradebot.backtest import _snapshot_from
from god_help_tradebot.confirm import confirm_candidate, confirm_candidate_bearish
from god_help_tradebot.fallback import FallbackEngine
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.research import write_json
from god_help_tradebot.selection_signals import SELECTION_RULES, SelectionArchive, _batch_series
from test_confirm import _broker, _flow
from test_fallback import CONFIG, at, snap


@pytest.mark.parametrize("confirm", [confirm_candidate, confirm_candidate_bearish])
@pytest.mark.parametrize("invalid", [
    {"large_out": None}, {"large_in": "nan"}, {"large_out": -1}, {"small_out": True},
    {"medium_in": "inf"}, {"large_in": 1e308, "large_out": 1e308}, {"symbol": "OTHER"},
])
def test_bad_flow_and_invalid_ratings_cannot_count_as_support(confirm, invalid):
    flow = {**_flow(10, 5), **invalid}
    if flow["large_out"] is None:
        del flow["large_out"]
    broker = _broker(flow, {"data": ["invalid"]})
    result = confirm(broker, "ABC", include_news=False, include_patterns=False)
    assert result.large_flow_ratio is None and result.net_capital_flow == 0
    assert result.signals_present == 0 and result.score == .5


@pytest.mark.parametrize("confirm", [confirm_candidate, confirm_candidate_bearish])
def test_ignore_mismatched_or_nonfinite_confirmation_inputs(confirm):
    report = confirm(
        _broker(None, {"symbol": "OTHER", "buy": 9}), "ABC",
        news_provider=lambda s: news.NewsReport("OTHER", 1, 3, 1, 3, 0, 0),
        pattern_provider=lambda s: patterns.PatternReport(s, float("nan"), "breakout", "", True),
        market_news=worldnews.MarketNewsReport(float("inf"), 1, None, 0, 0, 1),
    )
    assert report.score == report.threshold == .5
    assert report.signals_present == 0 and report.analyst_buy_ratio is None
    assert report.pattern_score is report.news_score is report.market_score is None


def test_no_directional_pattern_for_unchanged_highs_lows_or_tied_break():
    bars = [patterns.Bar(str(i), 10, 10, 10, 10, 100 * (i + 1)) for i in range(20)]
    assert patterns.detect_pattern(bars, "ABC").pattern is None
    assert patterns.detect_bear_pattern(bars, "ABC").pattern is None


def _market_broker(payload, calls, status=200):
    def fetch(symbols, category, span, **options):
        calls.append((symbols, category, span))
        return SimpleNamespace(status_code=status, json=lambda: payload)
    client = SimpleNamespace(market_data=SimpleNamespace(get_batch_history_bar=fetch))
    return SimpleNamespace(session=SimpleNamespace(data_client=client), daily_peak_mode=True)


def _row(when, price):
    return dict(time=when.isoformat(), open=price, high=price, low=price, close=price, volume=100)


@pytest.mark.parametrize("symbol,category", [("ABC", "US_STOCK"), ("SPY", "US_ETF"), ("QQQ", "US_ETF")])
@pytest.mark.parametrize("reverse", [False, True])
def test_tape_uses_correct_category_completed_candles_and_chronological_order(symbol, category, reverse):
    now = datetime.now(timezone.utc)
    rows = [_row(now - timedelta(minutes=5 * (6 - i)), 10 + i) for i in range(6)]
    rows += [_row(now - timedelta(minutes=1), 2), _row(now + timedelta(minutes=5), 1)]
    if reverse:
        rows.reverse()
    calls = []
    broker = _market_broker({"result": [{"symbol": symbol, "result": rows}]}, calls)
    assert patterns.trend_direction(broker, symbol) == "up"
    assert patterns.pattern_score_for_symbol(broker, symbol).score == 1
    assert patterns.bear_pattern_score_for_symbol(broker, symbol).pattern is None
    assert calls == [([symbol], category, "M5")] * 3


@pytest.mark.parametrize("bad", ["symbol", "timespan", "partial", "delayed", "conflict", "zero", "http"])
def test_failed_or_corrupt_series_cannot_set_trend_or_pattern(bad):
    rows = [_row(at(i * 5), 10 + i) for i in range(6)]
    group = {"symbol": "ABC", "result": rows}
    payload = {"result": [group]}
    if bad == "symbol":
        rows[-1]["symbol"] = "OTHER"
    if bad == "timespan":
        group["timespan"] = "M1"
    if bad == "partial":
        group["partial"] = True
    if bad == "delayed":
        payload["delayed"] = True
    if bad == "conflict":
        rows.append(_row(at(25), 1))
    if bad == "zero":
        for row in rows:
            row["volume"] = 0
    broker = _market_broker(payload, [], status=500 if bad == "http" else 200)
    assert patterns.trend_direction(broker, "ABC") is None
    assert not patterns.pattern_score_for_symbol(broker, "ABC").has_data


def test_synthetic_group_does_not_contaminate_another_symbols_live_selection():
    rows = [_row(at(5), 1)]
    payload = {"result": [{"symbol": "ABC", "result": rows},
                          {"symbol": "OTHER", "result": rows, "synthetic": True}]}
    assert list(_batch_series(payload, ["ABC", "OTHER"])) == ["ABC"]


@pytest.mark.parametrize("volume,days", [(True, 3), (1.0, 3.5), ("1", 4)])
def test_malformed_matched_volume_cannot_unlock_fallback_continuation(volume, days):
    engine = FallbackEngine()
    for i in range(3):
        item = snap(10 + i / 10, 13 + i, average_volume=1_200_000, selection_rules=SELECTION_RULES,
                    same_time_relative_volume=volume, selection_asof=at(15).isoformat(), selection_history_days=days)
        assert not engine.rank([item], at(13 + i), CONFIG)
    with pytest.raises(ValueError):
        _snapshot_from(SessionRecorder._snapshot_to_dict(item), when=at(15))


def test_archive_skips_fabricated_or_unusable_bars(tmp_path):
    bars = [_row(at(0), 1), dict(_row(at(5), 2), volume=True), dict(_row(at(10), 2), synthetic=True),
            dict(_row(at(15), 2), inferred=True), dict(_row(at(20), 2), partial=True)]
    write_json(tmp_path / "ABC-M5" / "page.json",
               dict(source="Webull OpenAPI", adjustment="unadjusted", bars=bars))
    times, _ = SelectionArchive(tmp_path)._load("ABC")
    assert list(times) == [at(0).timestamp()]


def test_malformed_ticker_sentiment_cannot_suppress_valid_news(monkeypatch):
    published = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    feed = [dict(time_published=published, ticker_sentiment=3)]
    for value in (True, 10**500, -.4):
        feed.append(dict(time_published=published, ticker_sentiment=[dict(ticker="ABC", ticker_sentiment_score=value)]))
    monkeypatch.setitem(news._SOURCE_STATE, "av_blocked_until", 0.0)
    monkeypatch.setattr(news, "_NEWS_CACHE", {})
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"feed": feed})
    monkeypatch.setattr(news.requests, "get", lambda *a, **kw: response)
    report = news.fetch_news_sentiment("ABC", api_key="test")
    assert report.article_count == report.bearish == 1


def test_only_recent_published_finite_market_news_can_move_threshold(monkeypatch):
    now = datetime.now(timezone.utc)
    def item(hours, score):
        return {"time_published": (now + timedelta(hours=hours)).strftime("%Y%m%dT%H%M%S"),
                "overall_sentiment_score": score}

    feed = [item(-1, .4), item(1, -.8), item(-25, -.8), {"overall_sentiment_score": 1},
            item(-1, "nan"), item(-1, "inf"), item(-1, True), item(-1, -2)]
    monkeypatch.setitem(news._SOURCE_STATE, "av_blocked_until", 0.0)
    monkeypatch.setattr(worldnews, "_cache", {"at": 0, "report": None})
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"feed": feed})
    monkeypatch.setattr(worldnews.requests, "get", lambda *a, **kw: response)
    report = worldnews.fetch_market_news(api_key="test")
    assert report.article_count == 1 and report.score == .7
    feed.clear()
    empty = worldnews.fetch_market_news(api_key="test", use_cache=False)
    assert empty.score == .5 and empty.article_count == 0
    assert worldnews.fetch_market_news(api_key="test") is empty
