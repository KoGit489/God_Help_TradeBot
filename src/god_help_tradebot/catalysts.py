"""Conservative event tags for already-fetched headlines. No sentiment or order logic."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
import re


# Each tag describes a *reported* event and a hypothesis to study. It does not
# establish materiality or causation. Keep the categories fixed across sessions.
PATTERNS = {
    "earnings_beat": ("long", r"\b(?:beats?|tops?|exceeds?) (?:wall street |analyst |quarterly )?(?:earnings|eps|profit|revenue) (?:estimates|expectations|forecasts)\b"),
    "earnings_miss": ("short", r"\b(?:miss(?:es|ed)?|falls? short of) (?:wall street |analyst |quarterly )?(?:earnings|eps|profit|revenue) (?:estimates|expectations|forecasts)\b"),
    "guidance_raised": ("long", r"\b(?:raises?|raised|lifts?|boosts?) (?:its )?(?:full[- ]year |annual |quarterly |fy ?\d{2,4} )?(?:earnings |revenue |profit )?(?:guidance|outlook|forecast)\b"),
    "guidance_cut": ("short", r"\b(?:cuts?|lowers?|lowered|reduces?|withdraws?) (?:its )?(?:full[- ]year |annual |quarterly |fy ?\d{2,4} )?(?:earnings |revenue |profit )?(?:guidance|outlook|forecast)\b"),
    "regulatory_clearance": ("long", r"\b(?:fda approves|fda clears|(?:gets?|receives?|wins?|secures?|granted) (?:us |u\.s\. )?fda (?:approval|clearance))\b"),
    "regulatory_setback": ("short", r"\b(?:fda rejects|fda (?:places|imposes) (?:a )?clinical hold|(?:gets?|receives?) (?:an? )?(?:fda )?complete response letter)\b"),
    "contract_won": ("long", r"\b(?:wins?|secures?|awarded) (?:a |an )?(?:new )?(?:\$[\d.,]+ ?(?:million|billion|m|b) )?(?:defense |government |supply )?contract\b"),
    "equity_offering": ("short", r"\b(?:announces?|prices?|priced|launches?) (?:an? )?(?:\$[\d.,]+ ?(?:million|billion|m|b) )?(?:(?:registered direct|public|follow-on) offering|stock offering)\b"),
    "bankruptcy": ("short", r"\b(?:files?|filed) for (?:chapter (?:7|11)|bankruptcy)\b"),
}
_MATCH = {tag: re.compile(pattern, re.I) for tag, (_, pattern) in PATTERNS.items()}
_TICKER = re.compile(r"(?<![\w.])(?:\$|(?:NASDAQ|NYSE|AMEX):\s*|\((?=[A-Z0-9.-]+\)))"
                     r"([A-Z][A-Z0-9.-]{0,19})(?![\w.-])")
_UNCERTAIN = re.compile(r"\?|\b(?:not|no|never|denies|rumor|rumored|if|may|might|could|would|expects?|anticipated|awaits?|seeks?|plans? to|set to|likely|why|should|investigation)\b", re.I)
SOURCES = ("alphavantage", "yahoo_rss")
MAX_EVENTS = 8


@dataclass(frozen=True)
class Catalyst:
    symbol: str
    source: str
    published_at: str
    category: str
    event_id: str


def recorded_tags(value, symbol: str, when: datetime) -> list[dict]:
    """Persist only tags. No headlines, article content, URLs or provider credentials."""
    from .execution_evidence import fresh, source_time

    if not isinstance(value, tuple) or when.utcoffset() is None:
        return []
    result = []
    for tag in value[:MAX_EVENTS]:
        if (isinstance(tag, Catalyst) and tag.symbol == symbol
                and isinstance(tag.category, str) and tag.category in PATTERNS
                and tag.source in SOURCES and isinstance(tag.event_id, str)
                and re.fullmatch(r"[0-9a-f]{24}", tag.event_id)
                and fresh(source_time(tag.published_at), when, 86400)):
            result.append(dict(symbol=symbol, category=tag.category, event_id=tag.event_id, source=tag.source,
                               asof=tag.published_at, available_at=when.isoformat()))
    return result


def classify(symbol: str, source: str, headlines: list[tuple[datetime, str]]) -> tuple[Catalyst, ...]:
    """Alpha Vantage has ticker associations. General RSS headlines must explicitly name the ticker."""
    if source not in SOURCES or not isinstance(symbol, str) or not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,19}", symbol):
        return ()
    events = {}
    for stamp, text in headlines[:50]:
        if not isinstance(text, str) or not isinstance(stamp, datetime) or stamp.utcoffset() is None:
            continue
        title = " ".join(text[:512].split())
        if source == "yahoo_rss":
            # The RSS reader appends a description after the headline. Avoid
            # tagging a different issuer from the article body.
            title = title.split(". ", 1)[0]
        mentions = set(_TICKER.findall(title))
        if (source == "yahoo_rss" or mentions) and mentions != {symbol}:
            continue
        if not title or _UNCERTAIN.search(title):
            continue
        published = stamp.astimezone(timezone.utc).isoformat()
        for tag, pattern in _MATCH.items():
            if pattern.search(title):
                event_id = sha256(f"{symbol}|{tag}|{title.casefold()}".encode(errors="replace")).hexdigest()[:24]
                event = Catalyst(symbol, source, published, tag, event_id)
                if event_id not in events or published < events[event_id].published_at:
                    events[event_id] = event
    return tuple(sorted(events.values(), key=lambda e: (e.published_at, e.event_id), reverse=True)[:MAX_EVENTS])
