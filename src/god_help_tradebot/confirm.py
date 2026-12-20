"""Confirmation signals that solidify a screened candidate before entry.

Pulls additional Webull OpenAPI data — capital flow (money in/out) and analyst
ratings — and combines them into a confirmation score. Used after the price,
volume, spread, and range filters pass, so only strong candidates reach entry.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import Any, Callable

from .broker import WebullSandboxBroker, US_STOCK_CATEGORY
from .catalysts import Catalyst
from .news import NewsReport, fetch_news_sentiment
from .patterns import PatternReport, bear_pattern_score_for_symbol, pattern_score_for_symbol
from .worldnews import MarketNewsReport, fetch_market_news, market_adjustment
from .selection_policy import blend_confirmation


@dataclass(frozen=True)
class ConfirmationReport:
    symbol: str
    score: float
    net_capital_flow: float
    large_flow_ratio: float | None
    analyst_buy_ratio: float | None
    news_score: float | None = None
    news_article_count: int = 0
    market_score: float | None = None
    market_article_count: int = 0
    pattern_score: float | None = None
    pattern_name: str | None = None
    signals_present: int | None = None
    passed: bool = False
    orderflow_score: float | None = None
    market_tape: str | None = None
    threshold: float = 0.5
    base_threshold: float = 0.5
    signal_profile: int = 0
    analyst_sell_ratio: float | None = None
    catalysts: tuple[Catalyst, ...] = field(default=(), repr=False, compare=False)


# Broad-market (SPY/QQQ) tape trading against the entry adds this to the bar; weights are unchanged.
HOSTILE_TAPE_PENALTY = 0.03


def _first_record(response: Any, symbol: str) -> dict[str, Any] | None:
    """An endpoint may return a bare record, a list or a data wrapper."""
    if getattr(response, "status_code", 200) != 200:
        return None

    def matches(row: Any) -> bool:
        return (isinstance(row, dict) and str(row.get("symbol", symbol)).upper() == symbol.upper()
                and not row.get("partial") and row.get("complete") is not False)

    payload = response.json()
    if isinstance(payload, dict) and "data" in payload:
        if not matches(payload):
            return None
        payload = payload["data"]
    if isinstance(payload, list):
        payload = payload[0] if payload else None
    return payload if matches(payload) else None


def _valid_report(report: Any, symbol: str | None = None) -> bool:
    score = getattr(report, "score", None)
    return (type(score) in (int, float) and 0 <= score <= 1
            and (symbol is None or str(getattr(report, "symbol", symbol)).upper() == symbol.upper()))


def capital_flow_score(broker: WebullSandboxBroker, symbol: str) -> tuple[float, float | None, float]:
    """Score capital flow: large (institutional) inflow outweighs outflow.

    Returns (score 0-1, large_flow_ratio, net_flow). Large flow ratio is the
    share of large inflow within total large flow; None when unavailable.
    """
    try:
        response = broker.session.data_client.fundamentals.get_capital_flow(symbol, US_STOCK_CATEGORY, count=1)
        record = _first_record(response, symbol)
        if not record:
            return 0.5, None, 0.0
        # Treat missing amounts as unknown. Substituting zero for missing outflow
        # would otherwise turn a partial record into a perfect bullish signal.
        amounts = [record[key] for key in ("large_in", "large_out", "medium_in", "medium_out", "small_in", "small_out")]
        if any(isinstance(v, bool) or not isfinite(float(v)) or float(v) < 0 for v in amounts):
            return 0.5, None, 0.0
        large_in, large_out, medium_in, medium_out, small_in, small_out = map(float, amounts)
    except Exception:
        return 0.5, None, 0.0

    total_large = large_in + large_out
    large_ratio = (large_in / total_large) if total_large > 0 else None
    net_flow = (large_in + medium_in + small_in) - (large_out + medium_out + small_out)

    if not isfinite(total_large) or not isfinite(net_flow):
        return 0.5, None, 0.0
    if large_ratio is None:
        return 0.5, None, net_flow
    # Map 0..1 ratio onto a 0..1 score where 0.5+ (more in than out) scores above half.
    return round(min(max(large_ratio, 0.0), 1.0), 4), large_ratio, net_flow


def _rating_shares(broker: WebullSandboxBroker, symbol: str) -> tuple[float | None, float | None]:
    """Count explicit recommendations. A hold is neither a buy nor a sell."""
    try:
        response = broker.session.data_client.instrument.get_analyst_rating(symbol, US_STOCK_CATEGORY)
        rating = _first_record(response, symbol)
    except Exception:
        return None, None
    if not rating:
        return None, None
    try:
        fields = [rating.get(key, 0) for key in ("buy", "strong_buy", "hold", "sell", "strong_sell")]
        fields.append(rating.get("under_perform", rating.get("underperform", 0)))
        if any(isinstance(v, bool) or not isfinite(float(v)) or float(v) < 0 for v in fields):
            return None, None
        buy, strong_buy, hold, sell, strong_sell, under = map(float, fields)
    except (ValueError, TypeError, OverflowError):
        return None, None
    total = buy + strong_buy + hold + sell + strong_sell + under
    if not isfinite(total) or total <= 0:
        return None, None
    return (buy + strong_buy) / total, (sell + strong_sell + under) / total


def analyst_rating_score(broker: WebullSandboxBroker, symbol: str) -> tuple[float, float | None]:
    buy_ratio, _ = _rating_shares(broker, symbol)
    return (0.5, None) if buy_ratio is None else (round(buy_ratio, 4), buy_ratio)


def confirm_candidate(
    broker: WebullSandboxBroker,
    symbol: str,
    *,
    min_score: float = 0.5,
    include_news: bool = True,
    news_provider: Callable[[str], NewsReport] | None = None,
    market_news: MarketNewsReport | None = None,
    pattern_provider: Callable[[str], PatternReport] | None = None,
    include_patterns: bool = True,
    include_orderflow: bool = False,
    market_tape: str | None = None,
    signal_profile: int = 0,
) -> ConfirmationReport:
    """Combine flow, analyst, news, and market-backdrop signals into a pass/fail.

    `market_news` is the broad macro/world backdrop fetched once per loop run and
    shared across candidates. When omitted, it is fetched on demand (cached).
    `market_tape` ("up"/"down") is the broad-index trend; a falling tape raises
    the bar for longs by HOSTILE_TAPE_PENALTY.
    """
    flow_score, large_ratio, net_flow = capital_flow_score(broker, symbol)
    rating_score, buy_ratio = analyst_rating_score(broker, symbol)
    from .orderflow import orderflow_score
    tape_flow = orderflow_score(broker, symbol) if include_orderflow else None

    news_score: float | None = None
    news_articles = 0
    catalysts = ()
    if include_news:
        provider = news_provider or fetch_news_sentiment
        try:
            report = provider(symbol)
            if (not _valid_report(report, symbol) or type(report.article_count) is not int
                    or report.article_count < 0 or (report.article_count == 0 and report.score != 0.5)):
                raise ValueError("invalid ticker news report")
            news_score = report.score
            news_articles = report.article_count
            if isinstance(report, NewsReport):
                catalysts = report.catalysts
        except Exception:
            news_score = None

    market_score: float | None = None
    market_articles = 0
    threshold = min_score
    if include_news:
        market = market_news
        if market is None:
            try:
                market = fetch_market_news()
            except Exception:
                market = None
        if (market is not None and _valid_report(market) and type(market.article_count) is int
                and market.article_count >= 0):
            market_score = market.score
            market_articles = market.article_count
            # A hostile macro backdrop raises the bar; a favorable one lowers it.
            threshold = round(min_score - market_adjustment(market), 4)
    if market_tape == "down":
        threshold = round(threshold + HOSTILE_TAPE_PENALTY, 4)

    pattern_score: float | None = None
    pattern_name: str | None = None
    if include_patterns:
        provider = pattern_provider or (lambda s: pattern_score_for_symbol(broker, s))
        try:
            pattern = provider(symbol)
            if _valid_report(pattern, symbol) and pattern.has_data and pattern.pattern is not None:
                pattern_score = pattern.score
                pattern_name = pattern.pattern
        except Exception:
            pattern_score = None

    # Blend whichever signals are present, normalizing weights to sum to 1.
    # Flow leads, then analysts, news, and chart pattern.
    score = blend_confirmation((flow_score, rating_score, news_score, pattern_score, tape_flow), signal_profile)

    # Count signal groups backed by real data (not neutral fallbacks).
    signals_present = (
        (1 if large_ratio is not None else 0)
        + (1 if buy_ratio is not None else 0)
        + (1 if news_articles > 0 else 0)
        + (1 if pattern_score is not None else 0)
        + (1 if tape_flow is not None else 0)
    )

    return ConfirmationReport(
        symbol=symbol.upper(),
        score=score,
        net_capital_flow=round(net_flow, 2),
        large_flow_ratio=large_ratio,
        analyst_buy_ratio=buy_ratio,
        news_score=news_score,
        news_article_count=news_articles,
        catalysts=catalysts,
        market_score=market_score,
        market_article_count=market_articles,
        pattern_score=pattern_score,
        pattern_name=pattern_name,
        signals_present=signals_present,
        passed=score >= threshold,
        orderflow_score=tape_flow,
        market_tape=market_tape,
        threshold=threshold,
        base_threshold=min_score,
        signal_profile=signal_profile,
    )


def _bear_flow_score(broker: WebullSandboxBroker, symbol: str) -> tuple[float, float | None, float]:
    """Mirror of capital_flow_score: large OUTflow share scores bearishness."""
    flow_score, large_ratio, net_flow = capital_flow_score(broker, symbol)
    if large_ratio is None:
        return flow_score, None, net_flow
    return round(1.0 - large_ratio, 4), large_ratio, net_flow


def _bear_rating_score(broker: WebullSandboxBroker, symbol: str) -> tuple[float, float | None, float | None]:
    buy, sell = _rating_shares(broker, symbol)
    return (0.5 if sell is None else round(sell, 4)), buy, sell


def confirm_candidate_bearish(
    broker: WebullSandboxBroker,
    symbol: str,
    *,
    min_score: float = 0.5,
    include_news: bool = True,
    news_provider: Callable[[str], NewsReport] | None = None,
    market_news: MarketNewsReport | None = None,
    pattern_provider: Callable[[str], PatternReport] | None = None,
    include_patterns: bool = True,
    include_orderflow: bool = False,
    market_tape: str | None = None,
    signal_profile: int = 0,
) -> ConfirmationReport:
    """Bearish mirror of confirm_candidate: every signal read in reverse.

    Capital outflow, sell-side analyst share, bearish news, and bearish chart
    patterns all push the score up. A hostile macro backdrop lowers the bar for
    shorts instead of raising it; a rising broad-index tape raises it.
    """
    flow_score, large_ratio, net_flow = _bear_flow_score(broker, symbol)
    rating_score, buy_ratio, sell_ratio = _bear_rating_score(broker, symbol)
    from .orderflow import orderflow_score
    bullish_flow = orderflow_score(broker, symbol) if include_orderflow else None
    tape_flow = 1 - bullish_flow if bullish_flow is not None else None

    news_score: float | None = None
    news_articles = 0
    catalysts = ()
    if include_news:
        provider = news_provider or fetch_news_sentiment
        try:
            report = provider(symbol)
            if (not _valid_report(report, symbol) or type(report.article_count) is not int
                    or report.article_count < 0 or (report.article_count == 0 and report.score != 0.5)):
                raise ValueError("invalid ticker news report")
            # Bearish news is the inverse of the bullish sentiment score.
            news_score = round(1.0 - report.score, 4)
            news_articles = report.article_count
            if isinstance(report, NewsReport):
                catalysts = report.catalysts
        except Exception:
            news_score = None

    market_score: float | None = None
    market_articles = 0
    threshold = min_score
    if include_news:
        market = market_news
        if market is None:
            try:
                market = fetch_market_news()
            except Exception:
                market = None
        if (market is not None and _valid_report(market) and type(market.article_count) is int
                and market.article_count >= 0):
            market_score = market.score
            market_articles = market.article_count
            # A hostile backdrop (score < 0.5) helps shorts: lower the bar.
            threshold = round(min_score + market_adjustment(market), 4)
    if market_tape == "up":
        threshold = round(threshold + HOSTILE_TAPE_PENALTY, 4)

    pattern_score: float | None = None
    pattern_name: str | None = None
    if include_patterns:
        provider = pattern_provider or (lambda s: bear_pattern_score_for_symbol(broker, s))
        try:
            pattern = provider(symbol)
            if _valid_report(pattern, symbol) and pattern.has_data and pattern.pattern is not None:
                pattern_score = pattern.score
                pattern_name = pattern.pattern
        except Exception:
            pattern_score = None

    score = blend_confirmation((flow_score, rating_score, news_score, pattern_score, tape_flow), signal_profile)

    signals_present = (
        (1 if large_ratio is not None else 0)
        + (1 if buy_ratio is not None else 0)
        + (1 if news_articles > 0 else 0)
        + (1 if pattern_score is not None else 0)
        + (1 if tape_flow is not None else 0)
    )

    return ConfirmationReport(
        symbol=symbol.upper(),
        score=score,
        net_capital_flow=round(net_flow, 2),
        large_flow_ratio=large_ratio,
        analyst_buy_ratio=buy_ratio,
        analyst_sell_ratio=sell_ratio,
        news_score=news_score,
        news_article_count=news_articles,
        catalysts=catalysts,
        market_score=market_score,
        market_article_count=market_articles,
        pattern_score=pattern_score,
        pattern_name=pattern_name,
        signals_present=signals_present,
        passed=score >= threshold,
        orderflow_score=tape_flow,
        market_tape=market_tape,
        threshold=threshold,
        base_threshold=min_score,
        signal_profile=signal_profile,
    )


__all__ = [
    "ConfirmationReport",
    "analyst_rating_score",
    "capital_flow_score",
    "confirm_candidate",
    "confirm_candidate_bearish",
]
