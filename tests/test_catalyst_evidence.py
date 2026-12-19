"""Research features must be observable by the decision clock and isolated from trading."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from god_help_tradebot import news
from god_help_tradebot.catalysts import classify, recorded_tags
from god_help_tradebot.confirm import confirm_candidate, confirm_candidate_bearish
from god_help_tradebot.float_evidence import ShareEvidence
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.worldnews import MarketNewsReport
from test_opening_diagnostics import BELL, observed, quote


def ts(seconds):
    return (BELL + timedelta(seconds=seconds)).isoformat()


@pytest.mark.parametrize("direction,verb,name,category", [
    ("bullish", "raises", "positive", "guidance_raised"),
    ("bearish", "cuts", "negative", "guidance_cut"),
])
def test_existing_news_reaches_the_replay_without_altering_confirmations(tmp_path, direction, verb, name, category):
    stamp = BELL - timedelta(minutes=30)
    title = f"Company (ABC) {verb} guidance. Private article text."
    report = news._news_from_headlines("ABC", [(stamp, title), (stamp, title)])
    assert [tag.category for tag in report.catalysts] == [category]
    confirm = confirm_candidate if direction == "bullish" else confirm_candidate_bearish

    def run(value):
        return confirm(SimpleNamespace(), "ABC", news_provider=lambda _: value, include_patterns=False,
                       market_news=MarketNewsReport(.5, 0, None, 0, 0, 0))

    actual = run(report)
    assert actual == run(replace(report, catalysts=()))
    assert actual.news_score > .5  # The bearish score already incorporates the inversion.
    SessionRecorder(tmp_path).record_confirmation(BELL, "ABC", direction, actual)
    text = (tmp_path / "2026-12-04.jsonl").read_text()
    assert "Private" not in text and "guidance." not in text
    row = json.loads(text)
    tag, = row["confirmations"]["ABC"][direction]["catalysts"]
    assert tag["asof"] == stamp.astimezone(timezone.utc).isoformat() and tag["available_at"] == ts(0)
    report = observed(tmp_path, [row, quote(0)])
    assert report["setups"][name + "_catalyst"]["missing_books"] == 1
    assert report["setups"][name + "_news"]["candidates"] == 1
    assert report["catalyst_categories"][category]["observed_symbol_days"] == 1
    report = observed(tmp_path, [row, quote(0), quote(2), quote(4, 14)])
    result = report["setups"][name + "_catalyst"]
    if direction == "bullish":
        assert result["equal_day_target_rate"] == 1
    else:
        assert result["unverified_borrow"] == 1 and result["equal_day_target_rate"] is None
    assert report["promotion_eligible"] is False
    tag["available_at"] = ts(1)
    assert observed(tmp_path, [row])["observed_symbol_days"]["catalysts"] == 0


def test_only_dated_single_issuer_av_titles_get_tags_but_all_scores_are_kept(monkeypatch):
    current = datetime.now(timezone.utc)
    ticker = {"ticker": "ABC", "ticker_sentiment_score": .4}
    other = dict(ticker, ticker="XYZ")
    article = dict(time_published=(current - timedelta(minutes=10)).strftime(news._NEWS_TIME_FORMAT),
                   ticker_sentiment=[ticker], title="Company beats earnings estimates")
    feed = [article, dict(article, title="Company cuts guidance", ticker_sentiment=[ticker, other]),
            dict(article, title="Company files for bankruptcy", ticker_sentiment=[other]),
            dict(article, title="Company receives FDA approval",
                 time_published=(current + timedelta(hours=1)).strftime(news._NEWS_TIME_FORMAT))]
    response = SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"feed": feed})
    calls = []
    monkeypatch.setattr(news, "_NEWS_CACHE", {})
    monkeypatch.setattr(news, "_SOURCE_STATE", {"av_blocked_until": 0})
    monkeypatch.setattr(news.requests, "get", lambda url, **kwargs: calls.append(url) or response)
    report = news.fetch_news_sentiment("ABC", api_key="fixture")
    assert calls == [news.NEWS_ENDPOINT]
    assert report.article_count == 2 and report.average_sentiment == .4
    assert [item.category for item in report.catalysts] == ["earnings_beat"]


def test_mixed_headlines_or_unattributed_material_do_not_imply_a_direction(tmp_path):
    items = [(BELL, headline) for headline in (
        "Company (ABC) may win a contract", "Rival (XYZ) receives FDA approval",
        "Company (ABC) rallies. Rival wins a contract", "Company (ABC) beats revenue estimates",
        "Company (ABC) rallies after rival (XYZ) files for bankruptcy",
        "(ABC) prices a $40 million public offering")]
    events = classify("ABC", "yahoo_rss", items)
    assert {item.category for item in events} == {"earnings_beat", "equity_offering"}
    assert not recorded_tags(events, "XYZ", BELL)
    assert not recorded_tags(events, "ABC", BELL + timedelta(hours=25))
    assert not recorded_tags(events, "ABC", BELL - timedelta(seconds=1))
    data = dict(asof=ts(0), news_score=.6, news_article_count=5, catalysts=recorded_tags(events, "ABC", BELL))
    report = observed(tmp_path, [dict(time=ts(0), confirmations={"ABC": {"bullish": data}})])
    assert report["observed_symbol_days"]["conflicting_catalysts"] == 1
    assert report["setups"]["positive_catalyst"]["candidates"] == 0
    assert report["setups"]["negative_catalyst"]["candidates"] == 0


def share(**fields):
    return dict(dict(symbol="ABC", asof=ts(-500), available_at=ts(-400), received_at=ts(-300),
                     source="fixture"), **fields)


def write_data(tmp_path, rows, folder="fundamentals"):
    path = tmp_path / "data" / folder / "2026-12-04.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def test_float_separate_publication_clocks_and_later_changes_cannot_improve_the_first_rank(tmp_path):
    write_data(tmp_path, [share(float_shares=1_000_000), share(shares_short=200_000, asof=ts(-86400)),
                          share(float_shares=200_000, asof=ts(-20), available_at=ts(2), received_at=ts(3))])
    data = [dict(time=ts(0), snapshots=[dict(symbol="ABC", volume=100_000)]),
            quote(0), quote(2, 10.5, 200), quote(3, 9.8), quote(4)]
    report = observed(tmp_path, data)
    assert report["observed_symbol_days"]["interest"] == 1
    assert report["share_quality"]["accepted_rows"] == 3
    for model in ("regular_float_turnover_long", "regular_float_turnover_short"):
        assert report["float_turnover"][model] == dict(observations=1, median_volume_over_float=.1)
        assert report["setups"][model]["candidates"] == 1
    for model in ("squeeze_setup", "failed_squeeze"):
        assert report["setups"][model]["candidates"] == 1
    # Keep recordings untouched. A new conflicting report invalidates cached
    # research while leaving the independently dated short count intact.
    write_data(tmp_path, [share(float_shares=1_000_000), share(float_shares=2_000_000), share(shares_short=200_000)])
    from god_help_tradebot.observed_specialists import observed_specialists
    candidates = [dict(time=ts(0), symbol="ABC", side=side, promotion_eligible=False, cohort="forward")
                  for side in ("long", "short")]
    report = observed_specialists(tmp_path, 1, candidates, tmp_path / "data")
    assert report["share_quality"]["conflicts"] == 1
    assert report["observed_symbol_days"]["shares_short"] == 1
    assert report["observed_symbol_days"]["float_shares"] == 0
    assert report["setups"]["squeeze_setup"]["candidates"] == 0


def test_original_premarket_observation_excludes_prior_day_volume_at_the_bell(tmp_path):
    write_data(tmp_path, [share(float_shares=1000)])
    sample = dict(time=ts(0), observed_at=ts(-20), symbol="ABC", promotion_eligible=False,
                  snapshot=dict(symbol="ABC", volume=500_000, extended_volume=100.0))
    write_data(tmp_path, [sample], "shadow")
    data = [dict(time=ts(0), snapshots=[sample["snapshot"]]), quote(1)]
    report = observed(tmp_path, data)
    assert report["float_turnover"]["preopen_float_turnover_short"]["median_volume_over_float"] == .1
    assert report["float_turnover"]["regular_float_turnover_short"]["observations"] == 0
    for sample in (dict(sample, observed_at=ts(-61)), dict(sample, observed_at=ts(3)),
                   dict(sample, snapshot=dict(symbol="ABC", volume=500_000))):
        write_data(tmp_path, [sample], "shadow")
        report = observed(tmp_path, data)
        assert all(row["observations"] == 0 for row in report["float_turnover"].values())


def test_shares_reject_undated_outstanding_inferred_expired_or_late_evidence(tmp_path):
    rows = [share(float_shares=1000, **kwargs) for kwargs in (
        {"source": ""}, {"available_at": None}, {"received_at": None}, {"asof": "2026-12-01"},
        {"delayed": True}, {"inferred": True}, {"synthetic": True}, {"estimated": True},
        {"asof": ts(-33*86400)}, {"available_at": ts(-301), "asof": ts(-300)}, {"available_at": ts(2)})]
    rows.extend([share(float_shares=True), share(shares_short=-1), share(shares_outstanding=1000)])
    write_data(tmp_path, rows + [share(float_shares=1000, expires_at=ts(-5)),
                                 share(shares_short=50, received_at=ts(20)), share(shares_short=100, received_at=ts(60))])
    shares = ShareEvidence()
    shares.load(tmp_path / "data" / "fundamentals" / "2026-12-04.jsonl", {"ABC"}, BELL + timedelta(seconds=60))
    assert shares.quality == dict(invalid_or_stale=len(rows), accepted_rows=2, after_window=1)
    assert shares.value("ABC", "float_shares", BELL) is None
    assert shares.value("ABC", "shares_short", BELL) is None
    assert shares.value("ABC", "shares_short", BELL + timedelta(seconds=20)) == 50
    assert shares.interest("ABC", BELL + timedelta(seconds=20)) is None
