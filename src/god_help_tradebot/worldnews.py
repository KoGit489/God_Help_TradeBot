"""Broad-market news layer: macro, monetary, financial-market, and world news.

Queries Alpha Vantage's NEWS_SENTIMENT endpoint by topic (not ticker) to gauge
the overall market backdrop — the kind of national/global news that moves whole
sectors. Produces a market-sentiment score that nudges the entry threshold up in
hostile conditions and down in favorable ones. When Alpha Vantage is unavailable
the broad-index (SPY, QQQ, DIA) Yahoo Finance RSS headlines are scored instead.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from . import news as _news
from .news import DEFAULT_TIMEOUT, NEWS_ENDPOINT, NEWS_FUNCTION, _env_api_key, _float

# Topics that capture broad market-moving coverage (macro, policy, world events).
GLOBAL_TOPICS = (
    "economy_macro",
    "economy_monetary",
    "economy_fiscal",
    "financial_markets",
    "finance",
)
MARKET_RSS_SYMBOLS = "SPY,QQQ,DIA"
_MARKET_LOOKBACK = timedelta(hours=24)

# Cache the broad market backdrop briefly so rapid successive candidate checks
# don't hammer the rate-limited API for identical macro news.
_CACHE_TTL_SECONDS = 60
_cache: dict[str, Any] = {"at": 0.0, "report": None}


@dataclass(frozen=True)
class MarketNewsReport:
    score: float
    article_count: int
    average_sentiment: float | None
    bullish: int
    bearish: int
    neutral: int
    source: str = "alphavantage"


def _label(score: float) -> str:
    if score >= 0.15:
        return "bullish"
    if score <= -0.15:
        return "bearish"
    return "neutral"


def _rss_market_report(now: float, latest: datetime) -> MarketNewsReport:
    headlines = _news.fetch_rss_headlines(MARKET_RSS_SYMBOLS, earliest=latest - _MARKET_LOOKBACK, latest=latest)
    if not headlines:
        return _cache_empty(now)
    scores = [_news.headline_sentiment(text) for _, text in headlines]
    labels = [_label(score) for score in scores]
    average = sum(scores) / len(scores)
    report = MarketNewsReport(round(min(max((average + 1.0) / 2.0, 0.0), 1.0), 4), len(scores), round(average, 4),
                              labels.count("bullish"), labels.count("bearish"), labels.count("neutral"),
                              source="yahoo_rss")
    _cache["at"] = now
    _cache["report"] = report
    return report


def _cache_empty(now: float) -> MarketNewsReport:
    report = MarketNewsReport(0.5, 0, None, 0, 0, 0)
    _cache.update(at=now, report=report)
    return report


def fetch_market_news(
    *,
    api_key: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    limit: int = 50,
    use_cache: bool = True,
) -> MarketNewsReport:
    """Fetch broad market/macro/world news and score the overall backdrop."""
    now = time.monotonic()
    cached = _cache.get("report")
    if use_cache and cached is not None and now - _cache["at"] < _CACHE_TTL_SECONDS:
        return cached

    key = api_key or _env_api_key() or "demo"
    latest = datetime.now(timezone.utc)
    earliest = latest - _MARKET_LOOKBACK
    if time.time() < _news._SOURCE_STATE["av_blocked_until"]:
        return _rss_market_report(now, latest)
    try:
        response = requests.get(
            NEWS_ENDPOINT,
            params={
                "function": NEWS_FUNCTION,
                "topics": ",".join(GLOBAL_TOPICS),
                "apikey": key,
                "limit": str(limit),
                "sort": "RELEVANCE",
                "time_from": earliest.strftime("%Y%m%dT%H%M"),
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        return _rss_market_report(now, latest)

    feed = payload.get("feed") if isinstance(payload, dict) else None
    if not isinstance(feed, list):
        if _news.alpha_vantage_unavailable(payload):
            _news._SOURCE_STATE["av_blocked_until"] = time.time() + _news._AV_UNAVAILABLE_SECONDS
        return _rss_market_report(now, latest)

    scores: list[float] = []
    bullish = bearish = neutral = 0
    for item in feed:
        if not isinstance(item, dict):
            continue
        try:
            published = datetime.strptime(item.get("time_published"), _news._NEWS_TIME_FORMAT).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        score = _float(item.get("overall_sentiment_score"))
        if not earliest <= published <= latest or score is None or not -1 <= score <= 1:
            continue
        scores.append(score)
        label = _label(score)
        if label == "bullish":
            bullish += 1
        elif label == "bearish":
            bearish += 1
        else:
            neutral += 1

    count = len(scores)
    if count == 0:
        return _cache_empty(now)

    average = sum(scores) / count
    # Map [-1, 1] to [0, 1]; 0.5 is a neutral backdrop.
    score = round(min(max((average + 1.0) / 2.0, 0.0), 1.0), 4)

    report = MarketNewsReport(
        score=score,
        article_count=count,
        average_sentiment=round(average, 4),
        bullish=bullish,
        bearish=bearish,
        neutral=neutral,
    )
    _cache["at"] = now
    _cache["report"] = report
    return report


def market_adjustment(report: MarketNewsReport, *, strength: float = 0.05) -> float:
    """Translate the market backdrop into a small threshold adjustment.

    A favorable backdrop (score > 0.5) lowers the bar slightly; a hostile one
    raises it. Bounded so macro news nudges rather than dominates the decision.
    """
    if report.article_count == 0:
        return 0.0
    return round((report.score - 0.5) * 2 * strength, 4)


__all__ = ["MarketNewsReport", "fetch_market_news", "market_adjustment", "GLOBAL_TOPICS"]
