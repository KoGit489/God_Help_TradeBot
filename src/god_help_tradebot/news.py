"""News sentiment layer for candidate confirmation.

Queries Alpha Vantage's NEWS_SENTIMENT endpoint for a symbol's recent coverage
and converts per-ticker sentiment into a 0-1 score. Coverage breadth matters:
more relevant recent articles with consistent sentiment score higher.

When Alpha Vantage is unavailable (premium-only, rate limited, or offline) the
symbol's Yahoo Finance RSS headlines are scored with a finance lexicon instead,
so confirmation still sees real news. Failures degrade gracefully to neutral.
"""

from __future__ import annotations

import os
import time as wall_time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
from math import isfinite
from pathlib import Path
from typing import Any

import requests
import re

from .catalysts import Catalyst, classify

NEWS_ENDPOINT = "https://www.alphavantage.co/query"
NEWS_FUNCTION = "NEWS_SENTIMENT"
DEFAULT_TIMEOUT = 10
RSS_ENDPOINT = "https://feeds.finance.yahoo.com/rss/2.0/headline"
RSS_TIMEOUT = 5
_RSS_HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; god-help-tradebot/0.1; +https://github.com/KoGit489)"}

# Alpha Vantage's free tier allows ~25 requests/day. Real reports are cached
# per symbol for the whole UTC day; empty/degraded results recheck after a
# short TTL so a transient blip doesn't freeze a symbol's news all day.
_NEWS_CACHE: dict[str, tuple[float, "NewsReport"]] = {}
_EMPTY_REPORT_TTL_SECONDS = 600
_RSS_REPORT_TTL_SECONDS = 1800
_AV_UNAVAILABLE_SECONDS = 6 * 3600
_RSS_FAILURE_BACKOFF_SECONDS = 300
_SOURCE_STATE = {"av_blocked_until": 0.0, "rss_blocked_until": 0.0}
_NEWS_LOOKBACK = timedelta(hours=72)
_NEWS_TIME_FORMAT = "%Y%m%dT%H%M%S"

_POSITIVE_WORDS = frozenset("""
    surge surges surged surging soar soars soared soaring jump jumps jumped rally rallies rallied
    climb climbs climbed gain gains gained rise rises rising rose spike spikes spiked skyrocket
    skyrockets skyrocketed rocket rockets beat beats tops topped upgrade upgrades upgraded outperform
    record approval approved approves clearance cleared breakthrough wins won award awarded contract
    partnership partners collaboration expands expansion launch launches launched raises raised boost
    boosts boosted strong stronger profit profitable profitability bullish buyback upbeat positive
    exceeds exceeded milestone acquire acquires acquisition rebound rebounds rebounded
""".split())
_NEGATIVE_WORDS = frozenset("""
    plunge plunges plunged plunging sink sinks sank tumble tumbles tumbled slump slumps slumped
    fall falls fell falling drop drops dropped crash crashes crashed slide slides slid tank tanks tanked
    miss misses missed downgrade downgrades downgraded underperform lawsuit lawsuits sued investigation
    probe subpoena fraud recall recalls halt halted halts delist delisting delisted noncompliance
    bankruptcy bankrupt default defaults dilution dilutive offering offerings loss losses weak weaker
    warning warns warned cut cuts slashed slashes layoffs resign resigns resigned bearish rejected
    rejection fails failed failure terminated termination short-seller negative
""".split())
_POSITIVE_PHRASES = ("price target raised", "raises guidance", "fda approval", "beats estimates",
                     "all-time high", "52-week high", "short squeeze")
_NEGATIVE_PHRASES = ("reverse split", "public offering", "going concern", "price target cut",
                     "lowers guidance", "cuts guidance", "52-week low", "class action", "misses estimates")


def headline_sentiment(text: str) -> float:
    """Lexicon sentiment of one headline in [-0.5, 0.5] (Alpha Vantage's typical scale)."""
    lowered = " ".join(str(text or "").lower().split())
    words = re.findall(r"[a-z][a-z'-]*", lowered)
    positive = sum(word in _POSITIVE_WORDS for word in words) + sum(phrase in lowered for phrase in _POSITIVE_PHRASES)
    negative = sum(word in _NEGATIVE_WORDS for word in words) + sum(phrase in lowered for phrase in _NEGATIVE_PHRASES)
    return round(0.5 * (positive - negative) / (positive + negative + 1), 4)


def fetch_rss_headlines(symbols: str, *, earliest: datetime, latest: datetime,
                        timeout: int = RSS_TIMEOUT) -> list[tuple[datetime, str]] | None:
    """Yahoo Finance RSS headlines published in [earliest, latest]; None when the feed is unavailable."""
    if wall_time.time() < _SOURCE_STATE["rss_blocked_until"]:
        return None
    try:
        response = requests.get(RSS_ENDPOINT, params={"s": symbols, "region": "US", "lang": "en-US"},
                                headers=_RSS_HEADERS, timeout=timeout)
        response.raise_for_status()
        root = ElementTree.fromstring(response.content)
    except Exception:
        _SOURCE_STATE["rss_blocked_until"] = wall_time.time() + _RSS_FAILURE_BACKOFF_SECONDS
        return None
    headlines: list[tuple[datetime, str]] = []
    seen: set[str] = set()
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        try:
            published = parsedate_to_datetime(item.findtext("pubDate") or "")
        except (TypeError, ValueError, IndexError):
            continue
        if published is None or published.tzinfo is None or not title or title.lower() in seen:
            continue
        if not earliest <= published.astimezone(timezone.utc) <= latest:
            continue
        seen.add(title.lower())
        description = re.sub(r"<[^>]+>", " ", item.findtext("description") or "")
        headlines.append((published, f"{title}. {description}".strip()))
    return headlines


def _news_from_headlines(symbol: str, headlines: list[tuple[datetime, str]]) -> "NewsReport":
    scores = [headline_sentiment(text) for _, text in headlines]
    if not scores:
        return NewsReport(symbol, 0.5, 0, None, 0, 0, 0, source="yahoo_rss")
    labels = [_label(score) for score in scores]
    average = sum(scores) / len(scores)
    coverage_component = min(len(scores) / 10.0, 1.0)
    score = round(0.5 + (average / 2.0) * (0.7 + 0.3 * coverage_component), 4)
    return NewsReport(symbol, min(max(score, 0.0), 1.0), len(scores), round(average, 4),
                      labels.count("bullish"), labels.count("bearish"), labels.count("neutral"), source="yahoo_rss",
                      catalysts=classify(symbol, "yahoo_rss", headlines))


def alpha_vantage_unavailable(payload: Any) -> bool:
    """Premium-only / rate-limit notices arrive as HTTP 200 without a feed."""
    return isinstance(payload, dict) and not isinstance(payload.get("feed"), list) and any(
        key in payload for key in ("Information", "Note", "Error Message"))


@dataclass(frozen=True)
class NewsReport:
    symbol: str
    score: float
    article_count: int
    average_sentiment: float | None
    bullish: int
    bearish: int
    neutral: int
    source: str = "alphavantage"
    catalysts: tuple[Catalyst, ...] = field(default=(), repr=False, compare=False)


@dataclass(frozen=True)
class ExchangeClosureNotice:
    closed_date: date
    early_close: time | None
    source: str


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


EXCHANGE_CLOSURE_LOOKBACK = timedelta(days=14)
_MARKET_CLOSURE_CACHE: dict[str, tuple[float, list[ExchangeClosureNotice]]] = {}
_MARKET_CLOSURE_TTL_SECONDS = 3600


def _label(score: float) -> str:
    if score >= 0.15:
        return "bullish"
    if score <= -0.15:
        return "bearish"
    return "neutral"


def _env_api_key() -> str | None:
    """Read ALPHAVANTAGE_API_KEY from the process environment or a repo-root .env."""
    key = os.environ.get("ALPHAVANTAGE_API_KEY")
    if key:
        return key
    path = Path.cwd() / ".env"
    if not path.exists():
        return None
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("ALPHAVANTAGE_API_KEY="):
            return line.split("=", 1)[1].strip().strip("\"'")
    return None


def fetch_exchange_closure_notices(
    *, api_key: str | None = None, timeout: int = DEFAULT_TIMEOUT,
) -> list[ExchangeClosureNotice]:
    key = api_key or _env_api_key() or "demo"
    now = datetime.now(timezone.utc)
    cache_key = f"closures:{now.date().isoformat()}"
    cached = _MARKET_CLOSURE_CACHE.get(cache_key)
    if cached is not None and wall_time.time() - cached[0] < _MARKET_CLOSURE_TTL_SECONDS:
        return cached[1]

    earliest = now - EXCHANGE_CLOSURE_LOOKBACK
    try:
        response = requests.get(
            NEWS_ENDPOINT,
            params={
                "function": NEWS_FUNCTION,
                "topics": "financial_markets,economy_macro",
                "apikey": key,
                "limit": "100",
                "time_from": earliest.strftime("%Y%m%dT%H%M"),
                "sort": "LATEST",
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        _MARKET_CLOSURE_CACHE[cache_key] = (wall_time.time(), [])
        return []

    feed = payload.get("feed") if isinstance(payload, dict) else None
    if not isinstance(feed, list):
        _MARKET_CLOSURE_CACHE[cache_key] = (wall_time.time(), [])
        return []

    notices: list[ExchangeClosureNotice] = []
    iso_pattern = re.compile(r"\b(2\d{3})-(\d{2})-(\d{2})\b")
    month_names = ("January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December")
    month_pattern = re.compile(rf"\b({'|'.join(month_names)})\s+(\d{{1,2}})(?:st|nd|rd|th)?(?:,)?\s+(2\d{{3}})\b", re.IGNORECASE)

    for item in feed:
        if not isinstance(item, dict):
            continue
        text = " ".join(str(item.get(field, "") or "") for field in ("title", "summary", "source"))
        lowered = text.lower()
        url = str(item.get("url") or "").lower()
        source_name = str(item.get("source") or "").lower()
        official_source = (
            "nyse.com" in url or "nasdaq.com" in url
            or "official nyse" in source_name or "official nasdaq" in source_name
        )
        if not official_source:
            continue
        if not ("nyse" in lowered or "nasdaq" in lowered or "u.s. stock market" in lowered or "us stock market" in lowered):
            continue
        if not re.search(r"\b(?:closed|close early|early close|closes early|market closure|will remain closed|will be closed|not open)\b", lowered):
            continue

        parsed_date = None
        match = iso_pattern.search(text)
        if match:
            try:
                parsed_date = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
            except ValueError:
                parsed_date = None
        if parsed_date is None:
            match = month_pattern.search(text)
            if match:
                month = month_names.index(match.group(1).title()) + 1
                try:
                    parsed_date = date(int(match.group(3)), month, int(match.group(2)))
                except ValueError:
                    parsed_date = None
        if parsed_date is None:
            continue

        early_close = None
        early_time_match = re.search(
            r"\b([12]?\d):([0-5]\d)\s*(a\.?m\.?|p\.?m\.?)\b",
            lowered,
        )
        if early_time_match and re.search(r"\b(?:early close|close early|closes early)\b", lowered):
            hour = int(early_time_match.group(1))
            minute = int(early_time_match.group(2) or 0)
            meridiem = early_time_match.group(3)
            if meridiem and "p" in meridiem and hour < 12:
                hour += 12
            if meridiem and "a" in meridiem and hour == 12:
                hour = 0
            if 1 <= hour <= 23:
                early_close = time(hour, minute)
        if early_close is None and re.search(r"\b(?:closed all day|markets? closed|will remain closed|will be closed|not open)\b", lowered):
            early_close = None
        source = str(item.get("url") or item.get("title") or "news source")
        notices.append(ExchangeClosureNotice(parsed_date, early_close, source[:300]))

    unique: dict[tuple[date, time | None, str], ExchangeClosureNotice] = {
        (notice.closed_date, notice.early_close, notice.source): notice for notice in notices
    }
    result = list(unique.values())
    _MARKET_CLOSURE_CACHE[cache_key] = (wall_time.time(), result)
    return result


def fetch_news_sentiment(
    symbol: str,
    *,
    api_key: str | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> NewsReport:
    """Fetch recent news sentiment for a symbol from Alpha Vantage.

    Uses the ALPHAVANTAGE_API_KEY from the environment or .env when set; otherwise
    falls back to the limited public demo key (IBM/AAPL coverage only). When
    Alpha Vantage is unreachable or refuses the request (premium-only/rate-limit
    notice), the symbol's Yahoo Finance RSS headlines are scored instead. An
    Alpha Vantage answer with no articles stays an empty (neutral) report.
    """
    symbol = symbol.upper()
    key = api_key or _env_api_key() or "demo"

    requested_at = datetime.now(timezone.utc)
    earliest = requested_at - _NEWS_LOOKBACK
    cache_key = f"{symbol}:{requested_at.date().isoformat()}"
    now = wall_time.time()
    cached = _NEWS_CACHE.get(cache_key)
    if cached is not None:
        cached_at, cached_report = cached
        if cached_report.source == "yahoo_rss":
            if now - cached_at < _RSS_REPORT_TTL_SECONDS:
                return cached_report
        elif cached_report.article_count > 0 or now - cached_at < _EMPTY_REPORT_TTL_SECONDS:
            return cached_report

    def _fallback() -> NewsReport:
        headlines = fetch_rss_headlines(symbol, earliest=earliest, latest=requested_at)
        report = NewsReport(symbol, 0.5, 0, None, 0, 0, 0) if headlines is None else _news_from_headlines(symbol, headlines)
        _NEWS_CACHE[cache_key] = (now, report)
        return report

    if now < _SOURCE_STATE["av_blocked_until"]:
        return _fallback()
    try:
        response = requests.get(
            NEWS_ENDPOINT,
            params={
                "function": NEWS_FUNCTION,
                "tickers": symbol,
                "apikey": key,
                "limit": "50",
                "time_from": earliest.strftime("%Y%m%dT%H%M"),
            },
            timeout=timeout,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception:
        return _fallback()

    feed = payload.get("feed") if isinstance(payload, dict) else None
    if not isinstance(feed, list):
        if alpha_vantage_unavailable(payload):
            _SOURCE_STATE["av_blocked_until"] = now + _AV_UNAVAILABLE_SECONDS
        return _fallback()

    scores: list[float] = []
    headlines: list[tuple[datetime, str]] = []
    bullish = bearish = neutral = 0
    for item in feed:
        if not isinstance(item, dict):
            continue
        try:
            published = datetime.strptime(item.get("time_published"), _NEWS_TIME_FORMAT).replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            continue
        if not earliest <= published <= requested_at:
            continue
        entries = item.get("ticker_sentiment", []) or []
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if str(entry.get("ticker", "")).upper() != symbol:
                continue
            score = _float(entry.get("ticker_sentiment_score"))
            if score is None or not isfinite(score) or not -1 <= score <= 1:
                continue
            scores.append(score)
            # Multi-company roundups cannot reliably attribute an event to
            # each issuer. They still contribute their normal sentiment.
            if isinstance(item.get("title"), str) and len(entries) == 1:
                headlines.append((published, item["title"]))
            label = _label(score)
            if label == "bullish":
                bullish += 1
            elif label == "bearish":
                bearish += 1
            else:
                neutral += 1

    count = len(scores)
    if count == 0:
        report = NewsReport(symbol, 0.5, 0, None, 0, 0, 0)
        _NEWS_CACHE[cache_key] = (now, report)
        return report

    average = sum(scores) / count
    coverage_component = min(count / 10.0, 1.0)
    score = round(0.5 + (average / 2.0) * (0.7 + 0.3 * coverage_component), 4)

    report = NewsReport(
        symbol=symbol,
        score=min(max(score, 0.0), 1.0),
        article_count=count,
        average_sentiment=round(average, 4),
        bullish=bullish,
        bearish=bearish,
        neutral=neutral,
        catalysts=classify(symbol, "alphavantage", headlines),
    )
    _NEWS_CACHE[cache_key] = (now, report)
    return report


__all__ = ["NewsReport", "fetch_news_sentiment", "fetch_rss_headlines", "headline_sentiment"]
