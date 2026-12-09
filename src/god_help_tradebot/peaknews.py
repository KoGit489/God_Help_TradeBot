"""News evidence for the peak detector: a direction-aware `peak.NewsSignal` for a held position.

Free, key-less RSS feeds supply the headlines: Yahoo Finance per symbol, and Google News for the macro backdrop
(Fed, inflation and jobs data, world events, market movers) and for the position's sector. Each headline is
tagged by small keyword lexicons (symbol catalysts, macro and geopolitical risk tone, scheduled event risk,
sector, mover-list chatter), weighted by recency, de-duplicated, and combined through `tanh` into a bounded
pressure (+1: a reversal against the position is likely, -1: the news supports continuing) and a freshness.

The lexicons are heuristics, not language understanding: they miss nuance and some headlines will be
mis-tagged. That is why news only nudges a technical detector here: `peak.judge_peak` bounds the points, lets
news amplify only an exit the technical evidence already supports, and never lets it start one.

`PeakNewsService.signal` never touches the network. It answers from its cache and refreshes stale sources on
daemon threads (at most one per scope), so a slow or dead feed can delay nothing; a failing source is backed
off and its evidence is dropped. `worldnews.fetch_market_news` is deliberately not folded in: it returns an
undated aggregate (no recency weighting is possible), calls `requests` directly (so it could block for the
better part of 15 seconds and bypasses the injectable fetch) and the monitor already reads it on its own.
"""

from __future__ import annotations

import html
import math
import re
import threading
import time
import xml.etree.ElementTree as ElementTree
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import quote, quote_plus

import requests

from . import news as _news
from .peak import LONG, SHORT, NewsSignal

YAHOO_RSS = _news.RSS_ENDPOINT
GOOGLE_RSS = "https://news.google.com/rss/search"
MAX_FEED_BYTES = 512 * 1024

SYMBOL_HALF_LIFE_MIN = 45.0
MACRO_HALF_LIFE_MIN = 90.0
SYMBOL_MAX_AGE_MIN = 6 * 60.0
MACRO_MAX_AGE_MIN = 3 * 60.0
EVENT_WINDOW_MIN = 120.0
FUTURE_TOLERANCE_MIN = 5.0

SYMBOL_GAIN = 1.5     # a fresh, decisive symbol catalyst maps to tanh(1.5) = 0.90
MACRO_GAIN = 0.5
SECTOR_GAIN = 0.4
EVENT_GAIN = 0.25     # scheduled event risk is capped small
MOVERS_GAIN = 0.25
SUPPORT_SCALE = 0.35  # supportive evidence is deliberately weaker than adverse evidence
STRONG_SYMBOL_WEIGHT = 0.5
CONFLICT_FLOOR = 0.4  # freshness multiplier when the evidence cancels out completely
MIN_FRESHNESS = 0.02
MAX_REASONS = 4
MAX_REASON_CHARS = 60
MAX_WORKERS = 4
MAX_TRACKED_SYMBOLS = 64

# Google News queries refreshed together as the macro scope (serialised; four requests per refresh).
MACRO_QUERIES: tuple[tuple[str, str], ...] = (
    ("fed", 'Fed OR FOMC OR "interest rates" OR Powell'),
    ("inflation", 'inflation OR CPI OR "jobs report" OR payrolls'),
    ("world", "war OR sanctions OR tariffs OR geopolitics"),
    ("movers", '"stock market today" OR "top gainers" OR "biggest movers"'),
)
SECTOR_QUERIES: dict[str, str] = {
    "biotech": "biotech OR pharma OR FDA stocks",
    "ev": 'EV OR "electric vehicle" stocks',
    "crypto": "bitcoin OR crypto stocks",
    "energy": "oil OR energy stocks OPEC",
    "semis": "semiconductor OR chip OR AI stocks",
    "banks": "bank OR financial stocks",
    "retail": "retail stocks consumer spending",
    "cannabis": "cannabis OR marijuana stocks",
    "china": "China stocks OR ADRs",
}
_SECTOR_ALIASES: dict[str, str] = {
    "biotech": "biotech", "biotechnology": "biotech", "pharma": "biotech", "pharmaceutical": "biotech",
    "pharmaceuticals": "biotech", "ev": "ev", "evs": "ev", "electric vehicle": "ev", "electric vehicles": "ev",
    "auto": "ev", "autos": "ev", "automotive": "ev", "crypto": "crypto", "cryptocurrency": "crypto",
    "bitcoin": "crypto", "blockchain": "crypto", "energy": "energy", "oil": "energy", "oil and gas": "energy",
    "oil & gas": "energy", "semis": "semis", "semiconductor": "semis", "semiconductors": "semis", "ai": "semis",
    "chips": "semis", "banks": "banks", "banking": "banks", "financials": "banks", "financial": "banks",
    "financial services": "banks", "retail": "retail", "retailers": "retail", "e-commerce": "retail",
    "cannabis": "cannabis", "marijuana": "cannabis", "china": "china", "chinese": "china",
}


@dataclass(frozen=True)
class NewsItem:
    """One dated headline; `published` is timezone-aware UTC."""
    title: str
    published: datetime
    source: str = ""


@dataclass(frozen=True)
class HeadlineTags:
    """What a headline is about. Every field comes from keyword lexicons, so treat it as a heuristic."""
    catalyst: float = 0.0        # symbol catalyst: -1 bearish .. +1 bullish
    catalyst_label: str = ""
    risk: float = 0.0            # market backdrop: -1 risk-off .. +1 risk-on
    risk_label: str = ""
    risk_kind: str = ""          # "macro" or "geopolitics"
    event: str = ""              # scheduled event the headline names (FOMC, CPI, ...)
    event_weight: float = 0.0
    sectors: tuple[str, ...] = ()
    tone: float = 0.0            # sector headlines only: lexicon sentiment scaled to [-1, 1]
    movers: bool = False         # mover-list chatter: "top gainers", "stocks moving"

    @property
    def has_evidence(self) -> bool:
        return bool(self.catalyst or self.risk or self.event or self.sectors or self.movers)


@dataclass(frozen=True)
class ScoredHeadline:
    item: NewsItem
    tags: HeadlineTags
    age_min: float
    weight: float  # recency weight in (0, 1]


@dataclass(frozen=True)
class _Rule:
    pattern: "re.Pattern[str]"
    sign: int
    severity: float
    label: str
    kind: str = ""


def _rules(*entries: tuple[int, float, str, str, str]) -> tuple[_Rule, ...]:
    return tuple(_Rule(re.compile(pattern, re.IGNORECASE), sign, severity, label, kind)
                 for sign, severity, label, kind, pattern in entries)


_CATALYST_RULES = _rules(
    (-1, 1.0, "dilution", "", (
        r"\b(?:public|secondary|direct|underwritten|follow-on|equity|stock|share|common stock) offerings?\b"
        r"|\bregistered direct\b|\bat[- ]the[- ]market\b|\bdilut\w+|\bshelf (?:registration|offering)\b"
        r"|\bprivate placement\b|\bpric(?:es|ing|ed)\b[^.]{0,40}\boffering\b")),
    (-1, 0.6, "financing", "",
     r"\b(?:debt|notes|bond|senior notes|convertible notes?) offerings?\b|\bconvertible (?:notes?|debentures?)\b"),
    (-1, 1.0, "reverse split", "", r"\breverse (?:stock )?split\b"),
    (-1, 1.0, "going concern", "", r"\bgoing concern\b|\bbankruptcy\b|\bchapter 11\b|\binsolven\w+"),
    (-1, 0.9, "delisting", "",
     r"\bdelist\w*|\bnon-?compliance\b|\bminimum bid\b|\blisting (?:standards|deficiency)\b"),
    (-1, 0.9, "halt", "", r"\bhalted\b|\bhalt\b|\bluld\b|\btrading (?:halts?|suspended|suspension)\b"),
    (-1, 1.0, "FDA rejection", "", (
        r"\bcomplete response letter\b|\bfda (?:rejects?|rejected|rejection|declines?|denies|refuses)\b"
        r"|\bclinical hold\b|\bfails? to (?:meet|reach) (?:its |the )?primary endpoint\b"
        r"|\bdid not meet (?:its |the )?primary endpoint\b|\btrial (?:fails|failed|failure)\b")),
    (-1, 0.8, "SEC probe", "",
     r"\bsec (?:investigat\w+|probe|subpoena|charges?|charged|sues|inquiry|enforcement|complaint|fines?|settlement)\b"),
    (-1, 0.7, "investigation", "", r"\b(?:investigation|probe|inquiry|subpoenas?)\b|\bdoj\b"),
    (-1, 0.8, "fraud", "", r"\bfraud\w*|\bindict\w+|\bcharged with\b|\bembezzl\w+"),
    (-1, 0.8, "short report", "", (
        r"\bshort[- ]seller\b|\bshort report\b|\bhindenburg\b|\bcitron\b|\bmuddy waters\b|\bspruce point\b"
        r"|\bscorpion capital\b")),
    (-1, 0.7, "guidance cut", "", (
        r"\b(?:cuts?|lowers?|slash(?:es|ed)?|withdraws?|suspends?|trims?) (?:its |full[- ]year |annual |fy ?\d* )*"
        r"(?:guidance|outlook|forecast)\b|\bprofit warning\b|\bwarns? (?:on|of) (?:profit|earnings|revenue)s?\b"
        r"|\bguidance (?:cut|lowered|withdrawn)\b")),
    (-1, 0.7, "earnings miss", "", (
        r"\bmiss(?:es|ed)? (?:on )?(?:wall street |analyst |street )?(?:estimates|expectations|forecasts|earnings"
        r"|revenue|profit)\b|\bearnings miss\b|\b(?:disappointing|weak|poor) (?:earnings|results|guidance|quarter)\b")),
    (-1, 0.5, "lawsuit", "", r"\bclass action\b|\blawsuits?\b|\bsued by\b"),
    (-1, 0.5, "downgrade", "", (
        r"\bdowngrade[sd]?\b|\bprice target (?:cut|lowered|slashed)\b|\b(?:cuts|lowers|slashes) (?:its )?price target\b")),
    (-1, 0.6, "exec exit", "", (
        r"\b(?:ceo|cfo|chief executive|chief financial officer|chairman)\b[^.]{0,30}"
        r"\b(?:resign\w*|steps? down|departs?|fired|ousted|exits?|leaves)\b")),
    (-1, 0.5, "recall", "", r"\brecalls?\b"),
    (1, 1.0, "FDA approval", "", (
        r"\bfda (?:approv\w+|clear\w+|grants?|authoriz\w+)\b|\bapproved by (?:the )?fda\b"
        r"|\bfda\b[^.]{0,20}\b(?:approval|clearance)\b|\bbreakthrough therapy\b")),
    (1, 0.6, "FDA fast track", "", r"\bfast track\b|\borphan drug\b"),
    (1, 1.0, "buyout", "", (
        r"\b(?:to be|being) acquired\b|\bbuyouts?\b|\btakeover (?:bid|offer)\b|\bmerger agreement\b|\btender offer\b"
        r"|\bgo(?:ing)? private\b|\btake[- ]private\b|\bagrees? to be (?:acquired|bought)\b")),
    (1, 0.8, "earnings beat", "", (
        r"\b(?:beats?|tops?|topped|exceeds?|crush(?:es|ed)?|smash(?:es|ed)?) (?:wall street |analyst |street )?"
        r"(?:estimates|expectations|forecasts|targets|earnings|revenue|profit)\b|\bearnings beat\b"
        r"|\b(?:raises?|raised|boosts?|boosted|lifts?|lifted|hikes?|hiked) (?:its |full[- ]year |annual |fy ?\d* )*"
        r"(?:guidance|outlook|forecast)\b|\brecord (?:revenue|earnings|quarter|sales|profit)\b")),
    (1, 0.7, "contract", "", (
        r"\b(?:wins?|won|awarded|secures?|secured|lands?|landed|receives?|received|signs?|signed) "
        r"(?:an? |the |its )?(?:\$[\d.,]+ ?(?:million|billion|m|b)? )?(?:[\w-]+ ){0,3}(?:contract|order|award|deal)s?\b"
        r"|\bcontract (?:win|award)s?\b|\bpurchase orders?\b")),
    (1, 0.5, "partnership", "", (
        r"\bpartner(?:s|ship|ships|ed)?\b|\bcollaborat\w+|\blicens(?:e|ing) (?:agreement|deal)\b"
        r"|\bstrategic (?:agreement|alliance)\b")),
    (1, 0.5, "upgrade", "", (
        r"\bupgrade[sd]?\b|\bprice target (?:raised|hiked|boosted|lifted)\b"
        r"|\b(?:raises|boosts|lifts|hikes) (?:its )?price target\b"
        r"|\binitiates? (?:coverage )?(?:with )?(?:a |an )?(?:buy|outperform|overweight)\b")),
    (1, 0.5, "buyback", "", r"\bbuy-?back\b|\bshare repurchase\b|\brepurchase (?:program|authorization)\b"),
)

_ACTORS = (r"iran\w*|israel\w*|gaza|lebanon|hamas|hezbollah|houthis?|russia\w*|ukrain\w*|taiwan\w*|north korea\w*"
           r"|middle east|west asia|syria\w*|yemen|red sea|hormuz|nato|kremlin|saudi|gulf")
_CONFLICT = (r"wars?|conflict|strikes?|attacks?|missiles?|escalat\w+|invasion|invad\w+|blockade|tensions?|hostilities"
             r"|offensive|airstrikes?|drones?|military|troops|nuclear")
# A war headline needs a named party and a conflict word, so "price war" and "Civil War drama" stay out.
_WAR_PATTERN = rf"\b(?:{_ACTORS})\b[^.]{{0,40}}\b(?:{_CONFLICT})\b|\b(?:{_CONFLICT})\b[^.]{{0,40}}\b(?:{_ACTORS})\b"

_RISK_RULES = _rules(
    (-1, 0.8, "war escalation", "geopolitics",
     r"\bceasefire (?:collapses|collapsed|broken|violated|ends|fails|falters)\b"),
    (1, 0.6, "tariff relief", "geopolitics", (
        r"\btariffs?\b[^.]{0,25}\b(?:pause\w*|eased?|eases|lifted|lifts|removed|rolled back|suspend\w*|delay\w*|cut"
        r"|reduc\w+|exempt\w*|relief|lower\w*|waiv\w+)\b|\b(?:pause\w*|eases?|lifts?|lifted|rolls? back|suspends?"
        r"|delays?|cuts?|removes?|lower\w*|reduc\w+|waiv\w+|zero) (?:the |new |trade |all |u\.s\. |us )*tariffs?\b"
        r"|\btrade deal\b|\bdeal reached\b")),
    (1, 0.6, "ceasefire", "geopolitics",
     r"\bceasefires?\b|\bpeace (?:deal|talks|agreement|plan)\b|\btruce\b|\bde-?escalat\w+"),
    (-1, 0.6, "tariffs", "geopolitics", r"\btrade wars?\b"),
    (-1, 0.7, "war escalation", "geopolitics", _WAR_PATTERN),
    (-1, 0.6, "tariffs", "geopolitics", r"\btariffs?\b|\bexport (?:ban|controls?|curbs?)\b"),
    (-1, 0.5, "geopolitical risk", "geopolitics",
     r"\bgeopolitic\w+|\bsabre[- ]rattling\b|\bgovernment shutdown\b|\bdebt ceiling\b"),
    (-1, 0.7, "hawkish Fed", "macro", (
        r"\bno (?:more )?rate cuts?\b|\brate cuts? (?:off the table|delayed|unlikely|hopes? (?:fade|dim)"
        r"|bets? (?:fade|slashed|pared))\b|\bfewer (?:rate )?cuts\b")),
    (-1, 0.8, "hawkish Fed", "macro", (
        r"\bhawkish\b|\brate hikes?\b|\bhik(?:e|es|ed|ing) (?:interest )?rates?\b|\brais(?:e|es|ed|ing) (?:interest )?rates?\b"
        r"|\bhigher for longer\b|\b(?:further|more) (?:rate )?(?:hikes|tightening)\b|\brate increases?\b"
        r"|\b(?:fed|fomc|powell|central bank|rate)\b[^.]{0,30}\bhik\w+")),
    (1, 0.8, "dovish Fed", "macro", (
        r"\bdovish\b|\brate cuts?\b|\bcuts? (?:interest )?rates?\b|\b(?:lower|lowers|lowered|lowering) (?:interest )?rates\b"
        r"|\bpolicy easing\b|\b(?:fed|policy|powell) pivot\b")),
    (-1, 0.7, "hot inflation", "macro", (
        r"\b(?:inflation|cpi|ppi|pce)\b[^.]{0,30}\b(?:hotter|surges?|accelerat\w+|jumps?|climbs?|rises?|rose|higher than expected"
        r"|above expectations|heats? up|re-?accelerat\w+|stubborn|sticky)\b|\bhot(?:ter)?[- ](?:than[- ]expected )?"
        r"(?:cpi|inflation|ppi|pce)\b|\bstubborn inflation\b")),
    (1, 0.7, "cooling inflation", "macro", (
        r"\b(?:inflation|cpi|ppi|pce)\b[^.]{0,30}\b(?:cools?|cooled|cooling|eases?|eased|easing|slows?|slowed|slowing"
        r"|falls?|fell|drops?|dropped|softens?|softer|cooler|lower than expected|below expectations|moderat\w+"
        r"|decelerat\w+)\b|\bcool(?:er)?[- ](?:than[- ]expected )?(?:cpi|inflation)\b|\bsoft landing\b|\bdisinflation\b")),
    (-1, 0.6, "hot jobs", "macro", (
        r"\b(?:jobs report|payrolls|nonfarm|employment|jobs|job growth|hiring)\W+(?:\w+\W+){0,2}(?:beats?|tops?"
        r"|strong\w*|robust|surg\w+|blowout|hot\w*|jump\w*|above expectations|better than expected)\b"
        r"|\bstrong (?:jobs|labor|labour)\b")),
    (-1, 0.7, "yields spike", "macro", (
        r"\b(?:treasury|bond|10-year|2-year|30-year)\s+yields?\b[^.]{0,20}\b(?:surge\w*|spike\w*|jump\w*|soar\w*"
        r"|climb\w*|rises?|rose|highest)\b|\bbond (?:selloff|sell-off|rout)\b")),
    (1, 0.5, "yields fall", "macro", (
        r"\b(?:treasury|bond|10-year|2-year|30-year)\s+yields?\b[^.]{0,20}\b(?:fall\w*|drop\w*|slide\w*|retreat\w*"
        r"|eases?|dip\w*|tumble\w*|slump\w*)\b")),
    (-1, 0.4, "market selloff", "macro", (
        r"\b(?:stocks?|stock market|wall street|dow|nasdaq|s&p(?: 500)?|futures|markets?)\b[^.]{0,25}\b(?:plunge\w*"
        r"|tumble\w*|tank\w*|sink\w*|slid\w*|slide\w*|crash\w*|sell-?off|retreat\w*|fall\w*|fell|drop\w*|slump\w*"
        r"|lower|dive\w*|rout\w*)\b|\bsell-?off\b|\bmarket rout\b|\brecession (?:fears?|risks?|warning|worries)\b"
        r"|\brisk[- ]off\b|\bflight to safety\b|\bvix (?:spikes?|surges?|jumps?|soars?)\b")),
    (1, 0.4, "market rally", "macro", (
        r"\b(?:stocks?|stock market|wall street|dow|nasdaq|s&p(?: 500)?|futures|markets?)\b[^.]{0,25}\b(?:rall\w+"
        r"|surg\w+|soar\w*|jump\w*|climb\w*|ris(?:e|es|ing)|rose|gain\w*|rebound\w*|record high|higher)\b"
        r"|\brisk[- ]on\b|\bbull market\b")),
)
_CONSUMER_NOISE = re.compile(
    r"\b(?:mortgages?|refinanc\w+|heloc|home equity|cd rates?|savings (?:account|rates?)|high-yield savings|hysa|apy"
    r"|credit cards?|auto loans?|student loans?|personal loans?|rent|insurance|coupons?|cashback|best rates?)\b",
    re.IGNORECASE)
# Backdrop tags are only trusted when the headline is about the US market, moves it now, and reports a policy or
# a data point rather than somebody's demand for one.
_MARKET_CUE = re.compile(
    r"\b(?:stocks?|shares|equit(?:y|ies)|wall street|futures|oil|crude|brent|wti|gold|energy|yields?"
    r"|treasur\w+|bonds?|dollar|investors?|traders?|safe[- ]haven|volatility|vix|sell-?off|rally|rout|dow|nasdaq"
    r"|s&p|commodit\w+|gas prices?)\b"
    r"|(?<!more )(?<!new )(?<!export )(?<!other )(?<!local )(?<!key )(?<!major )\bmarkets?\b", re.IGNORECASE)
_US_CENTRAL_BANK = re.compile(r"\b(?:fed|fomc|federal reserve|powell|warsh)\b", re.IGNORECASE)
_PRESSURE = re.compile(
    r"\b(?:demands?|demanded|urges?|urged|presses?|pressed|pressures?|pressured|pushes?|pushed|wants?|calls? (?:on|for)"
    r"|emails?|emailed|wrote|letter|slams?|blasts?|criticiz\w+|opposes?|lobb\w+|begs?|insists?)\b", re.IGNORECASE)
_FOREIGN = re.compile(
    r"\b(?:china\w*|chinese|india\w*|sensex|nifty|rupee|asx|australia\w*|japan\w*|nikkei|korea\w*|kospi|hong kong"
    r"|hang seng|europe\w*|euro ?zone|german\w*|france|french|ital\w+|spain|spanish|uk|britain|british|ftse|brazil\w*"
    r"|mexic\w*|canad\w*|turk\w*|nigeria\w*|pakistan\w*|indonesia\w*|zealand|asia\w*|emerging|argentin\w*"
    r"|south africa\w*|taiwan\w*|yuan|rbnz|rba|rbi|boe|ecb|boj)\b", re.IGNORECASE)
_US_MARKER = re.compile(
    r"\bU\.?S\.?A?\b|\bUnited States\b|\bAmerica\w*|(?i:\b(?:wall street|dow|nasdaq|s&p|treasur\w+)\b)")
_FED_LABELS = frozenset({"hawkish Fed", "dovish Fed"})
_TAPE_AND_YIELD_LABELS = frozenset({"yields spike", "yields fall", "market selloff", "market rally"})
_MACRO_DATA_LABELS = frozenset({"hot inflation", "cooling inflation", "hot jobs"})
_US_DATA = re.compile(r"\b(?:cpi|ppi|pce|non-?farm|payrolls?|jobs report|jobless claims|bls)\b", re.IGNORECASE)
_FOREIGN_BANK = re.compile(
    r"\b(?:rbnz|rba|rbi|boe|ecb|boj|pboc|snb|riksbank|bank of (?:england|japan|canada|korea))\b", re.IGNORECASE)


def _relevant(rule: _Rule, text: str) -> bool:
    if rule.kind == "geopolitics":
        return _MARKET_CUE.search(text) is not None
    if rule.label in _FED_LABELS:
        return (_US_CENTRAL_BANK.search(text) is not None and _FOREIGN_BANK.search(text) is None
                and _PRESSURE.search(text) is None)
    american = _US_MARKER.search(text) is not None
    if rule.label in _TAPE_AND_YIELD_LABELS or rule.label in _MACRO_DATA_LABELS:
        if _FOREIGN.search(text) is not None and not american:
            return False
    if rule.label in _MACRO_DATA_LABELS:
        return american or _US_DATA.search(text) is not None or _US_CENTRAL_BANK.search(text) is not None
    return True


_EVENT_RULES = tuple((label, weight, re.compile(pattern, re.IGNORECASE)) for label, weight, pattern in (
    ("FOMC", 1.0, (r"\bfomc\b|\bfed (?:rate |policy )?(?:decision|meeting|announcement|call)\b"
                   r"|\bfederal reserve (?:meeting|decision)\b|\bfed(?:eral reserve)? (?:holds|hikes|raises|cuts|lowers"
                   r"|keeps|leaves)\b|\b(?:fed|fomc)\b[^.]{0,25}\brate (?:decision|call)\b")),
    ("CPI", 0.9, r"\bcpi\b|\bconsumer price index\b|\binflation (?:report|data|reading|print)\b|\bppi\b|\bpce\b"),
    ("jobs report", 0.8,
     r"\bjobs report\b|\bnon-?farm payrolls?\b|\bpayrolls report\b|\bnfp\b|\bjobless claims\b|\bunemployment rate\b"),
    ("Fed chair", 0.8, (r"\bfed chair\w*|\bjackson hole\b|\bjerome powell\b|\bkevin warsh\b|\b(?:powell|warsh)(?:'s)? "
                        r"(?:says?|said|speaks?|signals?|warns?|testif\w+|press conference|remarks?|speech|comments?"
                        r"|guidance|testimony)\b")),
    ("GDP", 0.5, r"\bgdp\b"),
))
_US_ONLY_EVENTS = frozenset({"CPI", "jobs report", "GDP"})
_LEANS = {"hawkish Fed": "hawkish", "dovish Fed": "dovish", "hot inflation": "hot", "cooling inflation": "cool",
          "hot jobs": "hot"}
_EVENT_LEANS = {"FOMC": ("hawkish", "dovish"), "Fed chair": ("hawkish", "dovish"), "CPI": ("hot", "cool"),
                "jobs report": ("hot", "cool")}

_SECTOR_KEYWORDS = {name: re.compile(pattern, re.IGNORECASE) for name, pattern in {
    "biotech": (r"\bbiotech\w*|\bpharma\w*|\bdrug ?makers?\b|\bfda\b|\bclinical (?:trials?|data|holds?)\b"
                r"|\bphase (?:1|2|3|i{1,3})\b|\bxbi\b|\bvaccines?\b"),
    "ev": (r"\bevs?\b|\belectric (?:vehicles?|cars?)\b|\bauto ?makers?\b|\bauto sales\b|\btesla\b|\brivian\b"
           r"|\blucid\b"),
    "crypto": r"\bbitcoin\b|\bbtc\b|\bcrypto\w*|\bethereum\b|\bblockchain\b|\bstablecoins?\b|\bcoinbase\b",
    "energy": (r"\boil\b|\bcrude\b|\bopec\b|\bnatural gas\b|\blng\b|\benergy (?:stocks?|sector|prices?)\b|\bbrent\b"
               r"|\bwti\b|\bshale\b|\brefiner\w*|\bdrillers?\b"),
    "semis": (r"\bsemiconductors?\b|\bsemis\b|\bchip ?makers?\b|\bchip stocks?\b|\bchips? (?:sector|stocks?|demand|exports?"
              r"|shortage|giant)\b|\bnvidia\b|\bamd\b|\btsmc\b|\bgpus?\b|\bdata cent(?:er|re)s?\b"),
    "banks": r"\bbanks?\b|\bbanking\b|\blenders?\b|\bfinancials?\b|\bjpmorgan\b|\bgoldman\b",
    "retail": (r"\bretail\w*|\bconsumer (?:spending|confidence|sentiment)\b|\bsame-store sales\b|\bshoppers?\b"
               r"|\bblack friday\b|\be-?commerce\b"),
    "cannabis": r"\bcannabis\b|\bmarijuana\b|\bhemp\b|\bweed stocks\b",
    "china": r"\bchina\b|\bchinese\b|\bbeijing\b|\byuan\b|\bhang seng\b|\balibaba\b|\badrs?\b",
}.items()}
_CENTRAL_BANK = re.compile(r"\bcentral banks?\b|\bbank of [a-z]+\b", re.IGNORECASE)
_MACRO_STAT = re.compile(
    r"\b(?:jobs|job growth|payrolls?|nonfarm|employment|retail sales|gdp|cpi|ppi|pce|inflation|unemployment"
    r"|economic data|ism|pmi|jolts|housing starts|durable goods|consumer (?:confidence|sentiment))\b[^.]{0,35}"
    r"\b(?:beats?|tops?|topped|exceeds?|misses?|missed)\b|\b(?:beats?|tops?|topped|misses?|missed)\b[^.]{0,20}"
    r"\beconomists?\b", re.IGNORECASE)
_STAT_LABELS = frozenset({"earnings beat", "earnings miss"})
_TAPE_LABELS = frozenset({"market selloff", "market rally"})
_BROAD_TAPE = re.compile(r"\b(?:dow|s&p|nasdaq|wall street|stock market|futures)\b", re.IGNORECASE)
_MOVERS = re.compile(
    r"\b(?:gainers?|losers?|movers?)\b|\bstocks? (?:making|with) (?:the )?(?:biggest|big) moves?\b"
    r"|\bstocks? (?:moving|on the move)\b|\bmost active\b|\btrending stocks?\b|\bbiggest moves?\b", re.IGNORECASE)
_NEGATION = re.compile(
    r"\b(?:no|not|without|avoid\w*|cancel\w*|withdr[ae]w\w*|terminat\w*|scrap\w*|eliminat\w*|ends?|ended|resolv\w*"
    r"|emerg\w+ from)\W+(?:\w+\W+){0,2}$", re.IGNORECASE)
_STOPWORDS = frozenset("the and for with from that this are was has have its into over after amid says said new "
                       "will than not but out all can could may one two".split())


def _scan(rules: Sequence[_Rule], text: str, *, negation: bool = False) -> list[_Rule]:
    """Rules that match `text`. A matched span is blanked so that a later, more generic rule cannot re-match it."""
    hits: list[_Rule] = []
    for rule in rules:
        match = rule.pattern.search(text)
        if match is None:
            continue
        text = f"{text[:match.start()]}{' ' * (match.end() - match.start())}{text[match.end():]}"
        if negation and _NEGATION.search(text[max(0, match.start() - 30):match.start()]):
            continue
        hits.append(rule)
    return hits


def _resolve(hits: Sequence[_Rule], bullish_weight: float = 1.0) -> tuple[float, str, str]:
    """Net signed severity of the matched rules with the label and kind of the winning side."""
    bull = max((hit for hit in hits if hit.sign > 0), key=lambda hit: hit.severity, default=None)
    bear = max((hit for hit in hits if hit.sign < 0), key=lambda hit: hit.severity, default=None)
    if bull is not None and bear is not None:
        net = bullish_weight * bull.severity - bear.severity
    else:
        net = bull.severity if bull is not None else -bear.severity if bear is not None else 0.0
    if abs(net) < 0.1:
        return 0.0, "", ""
    winner = bull if net > 0 else bear
    return net, winner.label, winner.kind


@lru_cache(maxsize=4096)
def classify_headline(title: str) -> HeadlineTags:
    """Tag one headline with the lexicons (pure; cached)."""
    text = " ".join(str(title or "").split())
    if not text:
        return HeadlineTags()
    hits = _scan(_CATALYST_RULES, text, negation=True)
    if _MACRO_STAT.search(text):
        hits = [hit for hit in hits if hit.label not in _STAT_LABELS]
    catalyst, catalyst_label, _ = _resolve(hits, bullish_weight=0.8)
    if text.endswith("?"):
        catalyst *= 0.5
    sector_text = _CENTRAL_BANK.sub(" ", text)
    sectors = tuple(name for name, pattern in _SECTOR_KEYWORDS.items() if pattern.search(sector_text))
    noise = _CONSUMER_NOISE.search(text) is not None  # "best CD rates as the Fed cuts" is clickbait, not a backdrop
    risk_hits = [] if noise else [hit for hit in _scan(_RISK_RULES, text) if _relevant(hit, text)]
    if sectors and not _BROAD_TAPE.search(text):
        risk_hits = [hit for hit in risk_hits if hit.label not in _TAPE_LABELS]  # one sector's tape is sector news
    risk, risk_label, risk_kind = _resolve(risk_hits)
    foreign = _FOREIGN.search(text) is not None and _US_MARKER.search(text) is None
    event, event_weight = "", 0.0
    for label, weight, pattern in _EVENT_RULES:
        if weight > event_weight and not noise and not (foreign and label in _US_ONLY_EVENTS) and pattern.search(text):
            event, event_weight = label, weight
    tone = 0.0
    if sectors:
        sentiment = _news.headline_sentiment(text)
        tone = max(-1.0, min(1.0, 2.0 * sentiment)) if abs(sentiment) >= 0.15 else 0.0
    return HeadlineTags(round(catalyst, 3), catalyst_label if catalyst else "", risk, risk_label, risk_kind, event,
                        event_weight, sectors, tone, _MOVERS.search(text) is not None)


def normalize_sector(value: str | None) -> str | None:
    """Canonical sector name for a free-form sector label, or None when it is not one this module knows."""
    key = " ".join(str(value or "").lower().replace("&", " and ").replace("_", " ").split())
    key = _SECTOR_ALIASES.get(key) or _SECTOR_ALIASES.get(key.replace(" and ", " & "))
    return key if key in SECTOR_QUERIES else None


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _parse_date(value: str | None) -> datetime | None:
    try:
        parsed = parsedate_to_datetime((value or "").strip())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if parsed is None:
        return None
    return _aware(parsed).astimezone(timezone.utc)


def _strip_publisher(title: str, source: str) -> str:
    """Google News appends ' - Publisher' to every title; the publisher must not feed the lexicons."""
    for separator in (" - ", " – ", " — ", " | "):
        suffix = separator + source
        if source and title.endswith(suffix) and len(title) > len(suffix):
            return title[:-len(suffix)].rstrip()
    head, separator, tail = title.rpartition(" - ")
    if separator and 0 < len(tail) <= 40 and len(head.split()) >= 3:
        return head.rstrip()
    return title


def parse_rss(text: str, *, now: datetime | None = None, strip_publisher: bool = False) -> list[NewsItem]:
    """Dated items of an RSS 2.0 document. Raises ValueError (or ElementTree.ParseError) when the text is empty,
    oversized, garbled or not an RSS feed; a valid feed without items is a valid, empty result. Items with no or
    an unparseable date, or dated more than five minutes after `now`, are skipped."""
    if not isinstance(text, str) or not text.strip():
        raise ValueError("empty feed")
    if len(text) > MAX_FEED_BYTES:
        raise ValueError("feed too large")
    if re.search(r"<!(?:DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise ValueError("feed declares a DTD")
    root = ElementTree.fromstring(text.lstrip("\ufeff \t\r\n"))
    if root.tag != "rss":
        raise ValueError("not an RSS feed")
    latest = None if now is None else _aware(now) + timedelta(minutes=FUTURE_TOLERANCE_MIN)
    items: list[NewsItem] = []
    for node in root.iter("item"):
        title = html.unescape(" ".join((node.findtext("title") or "").split()))
        published = _parse_date(node.findtext("pubDate"))
        if not title or published is None or (latest is not None and published > latest):
            continue
        source = " ".join((node.findtext("source") or "").split())
        if strip_publisher:
            title = _strip_publisher(title, source)
        items.append(NewsItem(title[:300], published, source[:60]))
    return items


def normalize_title(title: str) -> str:
    """Lower-cased alphanumeric tokens of a headline; two copies of one story normalise to the same text."""
    return " ".join(re.findall(r"[a-z0-9]+", html.unescape(str(title or "")).lower()))


def _tokens(normalized: str) -> frozenset[str]:
    return frozenset(token for token in normalized.split() if len(token) >= 3 and token not in _STOPWORDS)


def _similar(left: frozenset[str], right: frozenset[str]) -> bool:
    return len(left) >= 4 and len(right) >= 4 and len(left & right) / len(left | right) >= 0.75


def score_headlines(items: Iterable[NewsItem], now: datetime, *, half_life_min: float = SYMBOL_HALF_LIFE_MIN,
                    max_age_min: float = SYMBOL_MAX_AGE_MIN) -> list[ScoredHeadline]:
    """Tag, recency-weight and de-duplicate headlines, freshest first.

    The weight is 0.5 ** (age / half_life). Items older than `max_age_min` or dated more than five minutes in the
    future are dropped. Copies of one story (same normalised title, or a near-identical token set among the
    headlines that carry evidence) count once, so syndication cannot inflate certainty.
    """
    now = _aware(now)
    dated: list[tuple[float, NewsItem]] = []
    for item in items:
        age = (now - _aware(item.published)).total_seconds() / 60.0
        if -FUTURE_TOLERANCE_MIN <= age <= max_age_min:
            dated.append((max(age, 0.0), item))
    dated.sort(key=lambda pair: pair[0])
    seen: set[str] = set()
    kept: list[frozenset[str]] = []
    scored: list[ScoredHeadline] = []
    for age, item in dated:
        key = normalize_title(item.title)
        if not key or key in seen:
            continue
        seen.add(key)
        tags = classify_headline(item.title)
        if tags.has_evidence:
            tokens = _tokens(key)
            if any(_similar(tokens, other) for other in kept):
                continue
            kept.append(tokens)
        scored.append(ScoredHeadline(item, tags, age, 0.5 ** (age / half_life_min)))
    return scored


def resolve_sector(sector: str | None, own: Sequence[ScoredHeadline]) -> str | None:
    """The sector whose news applies: the caller's (None when it is not one we know), else the sector that at least
    two, and at least half, of the symbol's own headlines are about (Yahoo's per-symbol feeds also carry peer and
    market stories, so one stray mention proves nothing), else None. An unknown sector has weight zero."""
    if sector:
        return normalize_sector(sector)
    counts: dict[str, int] = {}
    for headline in own:
        for name in headline.tags.sectors:
            counts[name] = counts.get(name, 0) + 1
    ranked = sorted(counts.items(), key=lambda pair: -pair[1])
    if not ranked:
        return None
    name, count = ranked[0]
    tied = len(ranked) > 1 and ranked[1][1] == count
    return name if count >= 2 and 2 * count >= len(own) and not tied else None


@dataclass(frozen=True)
class _Evidence:
    adverse: float  # signed severity in the position's frame: + adverse, - supportive
    weight: float
    age_min: float
    label: str
    tone: float = 0.0
    kind: str = ""


@dataclass(frozen=True)
class _Net:
    adverse: float
    support: float
    freshness: float
    lead: _Evidence


@dataclass(frozen=True)
class _Part:
    name: str
    gain: float
    cap: float
    net: _Net


def _net(evidence: Sequence[_Evidence]) -> _Net | None:
    """Recency-normalised, cluster-capped adverse and supportive mass of one component.

    Weights are relative to the freshest item, so the age of the evidence lives in `freshness` only. Items that share
    a label and a side form one cluster whose members count 1, 1/2, 1/4... (at most 1.5x the best), which caps what a
    pile of copies of one story can add. Coverage (distinct stories, capped at three) lifts freshness a little.
    """
    top = max((item.weight for item in evidence), default=0.0)
    if top <= 0.0:
        return None
    clusters: dict[tuple[str, bool], list[float]] = {}
    for item in evidence:
        clusters.setdefault((item.label, item.adverse > 0), []).append(abs(item.adverse) * item.weight / top)
    adverse = support = 0.0
    for (_, is_adverse), values in clusters.items():
        values.sort(reverse=True)
        total = min(sum(value * 0.5 ** index for index, value in enumerate(values)), 1.5 * values[0])
        if is_adverse:
            adverse += total
        else:
            support += total
    lead_side = adverse >= support
    lead = max((item for item in evidence if (item.adverse > 0) == lead_side),
               key=lambda item: abs(item.adverse) * item.weight)
    return _Net(adverse, support, top * (0.7 + 0.1 * min(len(evidence), 3)), lead)


def _age_text(age_min: float) -> str:
    minutes = int(round(age_min))
    if minutes < 1:
        return "just now"
    return f"{minutes}m ago" if minutes < 120 else f"{round(minutes / 60)}h ago"


def _reason(part: _Part, events: Sequence[_Evidence]) -> str:
    lead = part.net.lead
    if part.name == "symbol":
        return f"{lead.label} news {_age_text(lead.age_min)}"
    if part.name == "macro":
        return f"{'risk-off' if lead.tone < 0 else 'risk-on'} {lead.kind or 'macro'} {_age_text(lead.age_min)}"
    if part.name == "sector":
        return f"{lead.label} sector news ({'weak' if lead.tone < 0 else 'strong'})"
    if part.name == "event":
        lean = next((item.kind for item in events if item.label == lead.label and item.kind), "")
        return f"{lead.label} today ({lean})" if lean else f"{lead.label} today"
    return "named in movers lists"


def _event_lean(tags: HeadlineTags) -> str:
    lean = _LEANS.get(tags.risk_label, "")
    return lean if lean in _EVENT_LEANS.get(tags.event, ()) else ""


def _names_symbol(symbol: str, title: str) -> bool:
    if len(symbol) < 2:
        return False
    return re.search(rf"(?<![A-Za-z0-9$.])\$?{re.escape(symbol)}(?![A-Za-z0-9])", title) is not None


_EXCHANGE_TICKER = re.compile(
    r"\b(?i:nasdaq|nyse(?: american| arca| mkt)?|amex|otcqb|otcqx|otc|tsxv?|cboe)\s*:\s*\$?([A-Z][A-Z0-9.\-]{0,5})\b")
_CASHTAG = re.compile(r"(?<![A-Za-z0-9])\$([A-Z][A-Z0-9.]{0,5})\b")


def _about_other_company(symbol: str, title: str) -> bool:
    """A press-release style headline whose exchange tickers or cashtags do not include `symbol`: Yahoo's feed for
    one symbol also carries peers' stories, and a peer's dilution says nothing about this position."""
    cited = set(_EXCHANGE_TICKER.findall(title)) | set(_CASHTAG.findall(title))
    return bool(cited) and symbol not in cited


def _side(direction: Any) -> int:
    value = str(direction or "").strip().lower()
    if value in (LONG, "buy"):
        return 1
    if value in (SHORT, "sell"):
        return -1
    return 0


def build_signal(symbol_items: Iterable[NewsItem], macro_items: Iterable[NewsItem], direction: str, now: datetime,
                 sector: str | None = None, *, symbol: str | None = None) -> NewsSignal:
    """The news evidence for one position, from already-fetched headlines (pure: no I/O, no clock).

    `symbol_items` are the symbol's own headlines; `macro_items` the market-wide and sector headlines. Pressure is
    positive when the news makes a reversal against `direction` likelier and negative when it supports the
    position; freshness (0-1) is how recent and well covered the driving evidence is, lowered when the evidence
    conflicts. Adverse evidence may be strong but supportive evidence is capped small, scheduled event risk
    (FOMC, CPI, jobs, Powell within two hours) and mover-list chatter add a little adverse pressure to both
    directions, and macro/sector evidence is halved when the symbol has strong news of its own. Nothing usable
    gives exactly `NewsSignal()`. `symbol` enables the mover-list check on market-wide headlines and discards
    catalyst headlines that cite other companies' tickers but not this one.
    """
    side = _side(direction)
    if side == 0:
        return NewsSignal()
    now = _aware(now)
    own = score_headlines(symbol_items, now, half_life_min=SYMBOL_HALF_LIFE_MIN, max_age_min=SYMBOL_MAX_AGE_MIN)
    backdrop = score_headlines(macro_items, now, half_life_min=MACRO_HALF_LIFE_MIN, max_age_min=MACRO_MAX_AGE_MIN)
    if not own and not backdrop:
        return NewsSignal()
    target = resolve_sector(sector, own)
    ticker = str(symbol or "").strip().upper()

    catalysts = [_Evidence(-side * h.tags.catalyst, h.weight, h.age_min, h.tags.catalyst_label, h.tags.catalyst)
                 for h in own if h.tags.catalyst and not (ticker and _about_other_company(ticker, h.item.title))]
    risks = [_Evidence(-side * h.tags.risk, h.weight, h.age_min, h.tags.risk_label, h.tags.risk, h.tags.risk_kind)
             for h in backdrop if h.tags.risk]
    sectors = [_Evidence(-side * h.tags.tone, h.weight, h.age_min, target, h.tags.tone)
               for h in backdrop if target and target in h.tags.sectors and h.tags.tone]
    events = [_Evidence(h.tags.event_weight, h.weight, h.age_min, h.tags.event, kind=_event_lean(h.tags))
              for h in backdrop if h.tags.event and h.age_min <= EVENT_WINDOW_MIN]
    movers = [_Evidence(0.5, h.weight, h.age_min, "movers") for h in own if h.tags.movers]
    if ticker:
        movers += [_Evidence(0.5, h.weight, h.age_min, "movers") for h in backdrop
                   if h.tags.movers and _names_symbol(ticker, h.item.title)]

    background = 0.5 if any(abs(item.adverse) * item.weight >= STRONG_SYMBOL_WEIGHT for item in catalysts) else 1.0
    sector_trust = 1.0 if sector else 0.5  # a sector inferred from headline keywords is weaker than a given one
    parts = [_Part(name, gain, cap, net) for name, gain, cap, net in (
        ("symbol", SYMBOL_GAIN, 3.0, _net(catalysts)),
        ("macro", MACRO_GAIN * background, 1.5, _net(risks)),
        ("sector", SECTOR_GAIN * background * sector_trust, 1.0, _net(sectors)),
        ("event", EVENT_GAIN, 1.0, _net(events)),
        ("movers", MOVERS_GAIN, 1.0, _net(movers)),
    ) if net is not None]

    raw = gross_sum = fresh_sum = inner_sum = abs_sum = 0.0
    weighted: list[tuple[float, _Part]] = []
    for part in parts:
        net = part.net
        diff = net.adverse - net.support
        x = max(-part.cap, min(part.cap, diff if diff >= 0 else SUPPORT_SCALE * diff))
        gross = part.gain * min(part.cap, net.adverse + SUPPORT_SCALE * net.support)
        if gross <= 1e-9:
            continue
        raw += part.gain * x
        abs_sum += abs(part.gain * x)
        gross_sum += gross
        fresh_sum += gross * net.freshness
        inner_sum += gross * abs(diff) / (net.adverse + net.support)
        weighted.append((gross, part))
    if gross_sum <= 1e-9:
        return NewsSignal()
    cross = abs(raw) / abs_sum if abs_sum > 1e-9 else 1.0
    agreement = (inner_sum / gross_sum) * cross
    freshness = max(0.0, min(1.0, (fresh_sum / gross_sum) * (CONFLICT_FLOOR + (1.0 - CONFLICT_FLOOR) * agreement)))
    if freshness < MIN_FRESHNESS:
        return NewsSignal()
    weighted.sort(key=lambda pair: -pair[0])
    reasons = [_reason(part, events)[:MAX_REASON_CHARS] for _, part in weighted]
    if agreement < 0.5:
        reasons.insert(0, "mixed news signals")
    return NewsSignal(round(math.tanh(raw), 3) + 0.0, round(freshness, 3), tuple(reasons[:MAX_REASONS]))


def google_news_url(query: str) -> str:
    return f"{GOOGLE_RSS}?q={quote_plus(query)}+when:2h&hl=en-US&gl=US&ceid=US:en"


def yahoo_news_url(symbol: str) -> str:
    return f"{YAHOO_RSS}?s={quote(symbol, safe='')}&region=US&lang=en-US"


def fetch_url_text(url: str, timeout: float) -> str:
    """GET one feed URL with the repo's User-Agent. Raises on HTTP errors, oversized or too-slow responses."""
    deadline = time.monotonic() + max(timeout, 0.5) * 3
    with requests.get(url, headers=_news._RSS_HEADERS, timeout=timeout, stream=True) as response:
        response.raise_for_status()
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_content(chunk_size=16384):
            size += len(chunk)
            if size > MAX_FEED_BYTES:
                raise ValueError("feed too large")
            if time.monotonic() > deadline:
                raise TimeoutError("feed too slow")
            chunks.append(chunk)
        explicit_charset = "charset=" in str(response.headers.get("content-type", "")).lower()
        encoding = response.encoding if explicit_charset and response.encoding else "utf-8"
    return b"".join(chunks).decode(encoding, errors="replace")


_SYMBOL_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9.\-^=]{0,11}")


def _clean_symbol(symbol: Any) -> str | None:
    value = str(symbol or "").strip().upper()
    return value if _SYMBOL_PATTERN.fullmatch(value) else None


def _non_negative(value: Any, default: float) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) and number >= 0 else default


@dataclass
class _Source:
    key: str
    url: str
    ttl: float
    strip_publisher: bool
    items: tuple[NewsItem, ...] = ()
    fetched_at: float | None = None
    blocked_until: float = 0.0
    failing: bool = False
    error: str = ""


class PeakNewsService:
    """Cached, non-blocking news evidence for the monitor's peak exits.

    Scopes: `symbol:<SYM>` (Yahoo, `symbol_ttl`), `macro` (four Google News queries, `macro_ttl`) and
    `sector:<name>` (one Google query, `macro_ttl`, only for sectors asked about). `fetch_text(url, timeout)` is the
    only network access and is injectable. With `background=True` a stale scope is refreshed on one daemon thread
    (at most one per scope and `MAX_WORKERS` overall) while `signal` answers from the cache; with
    `background=False` the refresh runs inline, which keeps tests deterministic. A source that fails is backed off
    for `backoff` seconds and contributes nothing until a refresh succeeds. `clock` returns epoch seconds; it
    times the caches and, unless `now_provider` supplies a datetime, dates the headlines' ages.
    """

    def __init__(self, *, fetch_text: Callable[[str, float], str] | None = None,
                 clock: Callable[[], float] = time.time, background: bool = True,
                 now_provider: Callable[[], datetime] | None = None, symbol_ttl: float = 120.0,
                 macro_ttl: float = 900.0, timeout: float = 3.0, backoff: float = 300.0) -> None:
        self._fetch = fetch_text or fetch_url_text
        self._clock = clock
        self._background = bool(background)
        self._now_provider = now_provider
        self._symbol_ttl = _non_negative(symbol_ttl, 120.0)
        self._macro_ttl = _non_negative(macro_ttl, 900.0)
        self._timeout = _non_negative(timeout, 3.0) or 3.0
        self._backoff = _non_negative(backoff, 300.0)
        self._lock = threading.Condition()
        self._sources: dict[str, _Source] = {}
        self._groups: dict[str, list[str]] = {}
        self._in_flight: set[str] = set()
        self._last_used: dict[str, float] = {}

    def signal(self, symbol: str, direction: str, *, sector: str | None = None) -> NewsSignal:
        """News evidence for a held position; answers from the cache and never raises or blocks on the network."""
        try:
            return self._signal(symbol, direction, sector)
        except Exception:
            return NewsSignal()

    def status(self) -> dict[str, Any]:
        """Cache health for the log: cached headlines per scope, seconds since each source's last refresh,
        failing sources with their last error, and the scopes being refreshed right now."""
        try:
            stamp = self._clock()
            headlines = {"symbol": 0, "macro": 0, "sector": 0}
            ages: dict[str, float | None] = {}
            failing: dict[str, str] = {}
            with self._lock:
                for group, keys in self._groups.items():
                    scope = group.split(":", 1)[0]
                    for key in keys:
                        source = self._sources[key]
                        if source.failing:
                            failing[key] = source.error
                        else:
                            headlines[scope] += len(source.items)
                        ages[key] = None if source.fetched_at is None else round(max(0.0, stamp - source.fetched_at), 1)
                return {"headlines": headlines, "refresh_age_s": ages, "failing": failing,
                        "in_flight": sorted(self._in_flight),
                        "symbols": sorted(group.split(":", 1)[1] for group in self._groups if group.startswith("symbol:"))}
        except Exception:
            return {"headlines": {}, "refresh_age_s": {}, "failing": {}, "in_flight": [], "symbols": []}

    def wait_idle(self, timeout: float = 5.0) -> bool:
        """Block until no refresh is in flight (tests and shutdown); False when the timeout expired first."""
        deadline = time.monotonic() + timeout
        with self._lock:
            while self._in_flight:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._lock.wait(remaining)
        return True

    def _signal(self, symbol: str, direction: str, sector: str | None) -> NewsSignal:
        ticker = _clean_symbol(symbol)
        if ticker is None or _side(direction) == 0:
            return NewsSignal()
        stamp = self._clock()
        own_group = f"symbol:{ticker}"
        self._refresh_due((own_group, "macro"), stamp)
        now = self._now_utc()
        own = self._items(own_group)
        target = resolve_sector(sector, score_headlines(own, now))
        backdrop = self._items("macro")
        if target:
            self._refresh_due((f"sector:{target}",), stamp)
            backdrop += self._items(f"sector:{target}")
        self._touch(own_group, stamp)
        return build_signal(own, backdrop, direction, now, sector, symbol=ticker)

    def _now_utc(self) -> datetime:
        if self._now_provider is not None:
            try:
                value = self._now_provider()
            except Exception:
                value = None
            if isinstance(value, datetime):
                return _aware(value).astimezone(timezone.utc)
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc)

    def _make_sources(self, group: str) -> list[str]:
        scope, _, name = group.partition(":")
        if scope == "symbol":
            specs = [(f"yahoo:{name}", yahoo_news_url(name), self._symbol_ttl, False)]
        elif scope == "sector":
            specs = [(f"google:sector:{name}", google_news_url(SECTOR_QUERIES[name]), self._macro_ttl, True)]
        else:
            specs = [(f"google:{label}", google_news_url(query), self._macro_ttl, True) for label, query in MACRO_QUERIES]
        for key, url, ttl, strip in specs:
            self._sources[key] = _Source(key, url, ttl, strip)
        return [spec[0] for spec in specs]

    def _ensure(self, group: str) -> list[_Source]:
        if group not in self._groups:
            self._groups[group] = self._make_sources(group)
        return [self._sources[key] for key in self._groups[group]]

    @staticmethod
    def _due(source: _Source, stamp: float) -> bool:
        if stamp < source.blocked_until:
            return False
        return source.failing or source.fetched_at is None or stamp - source.fetched_at >= source.ttl

    def _items(self, group: str) -> tuple[NewsItem, ...]:
        with self._lock:
            if group not in self._groups:
                return ()
            return tuple(item for key in self._groups[group] if not self._sources[key].failing
                         for item in self._sources[key].items)

    def _touch(self, group: str, stamp: float) -> None:
        with self._lock:
            self._last_used[group] = stamp
            stale = sorted((name for name in self._groups if name.startswith("symbol:") and name not in self._in_flight),
                           key=lambda name: self._last_used.get(name, 0.0))
            for name in stale[:max(0, len(stale) - MAX_TRACKED_SYMBOLS)]:
                for key in self._groups.pop(name):
                    self._sources.pop(key, None)
                self._last_used.pop(name, None)

    def _refresh_due(self, groups: Sequence[str], stamp: float) -> None:
        launch: list[str] = []
        with self._lock:
            for group in groups:
                sources = self._ensure(group)
                if group in self._in_flight or not any(self._due(source, stamp) for source in sources):
                    continue
                if self._background and len(self._in_flight) >= MAX_WORKERS:
                    continue
                self._in_flight.add(group)
                launch.append(group)
        for group in launch:
            if not self._background:
                self._run_group(group)
                continue
            try:
                threading.Thread(target=self._run_group, args=(group,), name=f"peaknews-{group}", daemon=True).start()
            except Exception:
                self._finish(group)

    def _finish(self, group: str) -> None:
        with self._lock:
            self._in_flight.discard(group)
            self._lock.notify_all()

    def _run_group(self, group: str) -> None:
        """Refresh the due sources of one scope, one request at a time. Never raises (it may run on a daemon thread)."""
        try:
            with self._lock:
                keys = list(self._groups.get(group, ()))
            for key in keys:
                with self._lock:
                    source = self._sources.get(key)
                    if source is None or not self._due(source, self._clock()):
                        continue
                self._refresh_source(source)
        except Exception:
            pass
        finally:
            self._finish(group)

    def _refresh_source(self, source: _Source) -> None:
        try:
            items = parse_rss(self._fetch(source.url, self._timeout), now=self._now_utc(),
                              strip_publisher=source.strip_publisher)
            error = ""
        except Exception as exc:
            items, error = None, f"{type(exc).__name__}: {exc}"[:80]
        with self._lock:
            stamp = self._clock()
            if items is None:
                source.failing, source.error, source.blocked_until = True, error, stamp + self._backoff
            else:
                source.items, source.fetched_at = tuple(items), stamp
                source.failing, source.error, source.blocked_until = False, "", 0.0


__all__ = ["HeadlineTags", "NewsItem", "PeakNewsService", "ScoredHeadline", "build_signal", "classify_headline",
           "fetch_url_text", "normalize_sector", "parse_rss", "score_headlines"]
