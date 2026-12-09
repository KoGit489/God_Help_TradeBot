import math
import threading
import time
import xml.etree.ElementTree as ElementTree
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from urllib.parse import parse_qs, urlparse
from xml.sax.saxutils import escape

import pytest
import requests

from god_help_tradebot import peak, peaknews
from god_help_tradebot.peak import LONG, SHORT, NewsSignal
from god_help_tradebot.peaknews import (
    NewsItem, PeakNewsService, build_signal, classify_headline, fetch_url_text, normalize_sector, parse_rss,
    score_headlines,
)

NOW = datetime(2026, 12, 9, 15, 0, tzinfo=timezone.utc)
DILUTION = "XYZ announces pricing of $20 million public offering"
CONTRACT = "XYZ wins $5 million contract with Navy"
HAWKISH = "Fed poised to raise rates as inflation stays high"
RISK_OFF = "Stocks tumble as Treasury yields surge to 5%"
RISK_ON = "Stocks rally as Treasury yields fall"
FOMC_TODAY = "FOMC decision today: what to expect"


def _item(title, minutes_ago, source=""):
    return NewsItem(title, NOW - timedelta(minutes=minutes_ago), source)


def _rss(*entries):
    """An RSS document; each entry is (title, minutes_ago or None for undated[, publisher])."""
    items = []
    for title, minutes_ago, *publisher in entries:
        date = ""
        if minutes_ago is not None:
            date = f"<pubDate>{format_datetime(NOW - timedelta(minutes=minutes_ago), usegmt=True)}</pubDate>"
        source = f"<source>{escape(publisher[0])}</source>" if publisher else ""
        items.append(f"<item><title>{escape(title)}</title>{date}{source}</item>")
    body = "".join(items)
    return f'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>feed</title>{body}</channel></rss>'


EMPTY_FEED = _rss()
BIOTECH_TAPE = [_item("Biotech stocks tumble as XBI falls", 10), _item("Biotech funding drought deepens, shares slide", 20)]

_GOOGLE = {peaknews.google_news_url(query): label for label, query in peaknews.MACRO_QUERIES}
_GOOGLE.update({peaknews.google_news_url(query): f"sector:{name}" for name, query in peaknews.SECTOR_QUERIES.items()})


def _key(url):
    if "finance.yahoo.com" in url:
        return "yahoo:" + parse_qs(urlparse(url).query)["s"][0]
    return _GOOGLE[url]


class Feed:
    """Canned `fetch_text`: answers by feed key, records every request, raises when the answer is an exception."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def __call__(self, url, timeout):
        key = _key(url)
        self.calls.append(key)
        answer = self.routes.get(key, EMPTY_FEED)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def count(self, prefix):
        return sum(1 for call in self.calls if call.startswith(prefix))


class GatedFeed(Feed):
    """A feed that hangs until the gate opens, to stand for a dead server."""

    def __init__(self, routes=None):
        super().__init__(routes)
        self.gate = threading.Event()
        self.entered = threading.Semaphore(0)

    def __call__(self, url, timeout):
        self.entered.release()
        self.gate.wait(5.0)
        return super().__call__(url, timeout)


class Clock:
    def __init__(self):
        self.now = NOW.timestamp()

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def _service(routes=None, **kwargs):
    feed, clock = Feed(routes), Clock()
    return PeakNewsService(fetch_text=feed, clock=clock, background=False, **kwargs), feed, clock


def _signal(own, macro, direction=LONG, **kwargs):
    return build_signal(own, macro, direction, NOW, **kwargs)


# --- classification -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("title, label", [
    ("XYZ announces pricing of $20 million public offering", "dilution"),
    ("XYZ announces 1-for-10 reverse stock split", "reverse split"),
    ("XYZ receives Nasdaq delisting notice", "delisting"),
    ("Trading halted in XYZ after volatility", "halt"),
    ("FDA rejects XYZ drug application", "FDA rejection"),
    ("SEC investigation into XYZ disclosed", "SEC probe"),
    ("Auditor raises going concern doubt at XYZ", "going concern"),
    ("XYZ cuts full-year guidance", "guidance cut"),
])
def test_bearish_symbol_catalysts_are_tagged(title, label):
    tags = classify_headline(title)
    assert tags.catalyst_label == label and tags.catalyst <= -0.7


@pytest.mark.parametrize("title, label", [
    (CONTRACT, "contract"),
    ("FDA approves XYZ's drug", "FDA approval"),
    ("XYZ to be acquired by Foo in all-cash deal", "buyout"),
    ("XYZ beats estimates, raises guidance", "earnings beat"),
])
def test_bullish_symbol_catalysts_are_tagged(title, label):
    tags = classify_headline(title)
    assert tags.catalyst_label == label and tags.catalyst >= 0.7


def test_negated_catalysts_vanish_and_questions_are_halved():
    assert classify_headline("XYZ withdraws public offering").catalyst == 0
    assert classify_headline("XYZ cancels public offering").catalyst == 0
    assert classify_headline("XYZ faces dilution").catalyst == -1.0
    assert classify_headline("Is XYZ facing dilution?").catalyst == -0.5


def test_a_macro_statistic_that_beats_is_not_an_earnings_beat():
    tags = classify_headline("Jobs report beats expectations as payrolls surge")
    assert tags.catalyst == 0 and tags.risk_label == "hot jobs" and tags.event == "jobs report"


@pytest.mark.parametrize("title, label, sign, kind", [
    (HAWKISH, "hawkish Fed", -1, "macro"),
    ("Fed signals no rate cuts this year", "hawkish Fed", -1, "macro"),
    ("Fed delivers rate cut as Powell sounds dovish", "dovish Fed", 1, "macro"),
    ("US CPI hotter than expected", "hot inflation", -1, "macro"),
    ("US inflation cools more than expected in latest CPI report", "cooling inflation", 1, "macro"),
    ("Jobs report beats expectations as payrolls surge", "hot jobs", -1, "macro"),
    (RISK_OFF, "yields spike", -1, "macro"),
    (RISK_ON, "yields fall", 1, "macro"),
    ("Oil jumps as Iran war escalates, stocks fall", "war escalation", -1, "geopolitics"),
    ("Ceasefire collapses, oil surges and stocks slide", "war escalation", -1, "geopolitics"),
    ("Ceasefire holds as Gaza truce lifts stocks", "ceasefire", 1, "geopolitics"),
    ("Trump tariffs on China send stocks tumbling", "tariffs", -1, "geopolitics"),
    ("US pauses tariffs on Mexico, stocks rally", "tariff relief", 1, "geopolitics"),
])
def test_macro_and_geopolitical_tone_is_tagged(title, label, sign, kind):
    tags = classify_headline(title)
    assert (tags.risk_label, tags.risk_kind) == (label, kind) and tags.risk * sign > 0.3


@pytest.mark.parametrize("title", [
    "Civil War drama tops the box office",
    "Airlines in a price war as fares fall",
    "Man City hit with sanctions",
    "Report details Iran war cost to taxpayers",
    "Mortgage rates today: lock in a low rate before the Fed hikes",
    "Best CD rates today: earn 4.5% APY as the Fed cuts rates",
    "RBNZ hikes rates to 3.0%",
    "Bank of England raises interest rates",
    "Trump urges Fed to cut rates",
    "China CPI rises 0.4%",
    "Annual inflation rose to 6.5% in November",
    "Laurene Powell Jobs backs new media venture",
    "China's zero tariffs bring African coffee to more markets",
])
def test_lookalike_headlines_carry_no_backdrop_evidence(title):
    tags = classify_headline(title)
    assert not tags.risk and not tags.event


def test_a_foreign_central_banks_hike_is_not_a_hawkish_fed_even_beside_a_fed_mention():
    tags = classify_headline("Fed Rate Call Looms, RBNZ Hikes to 3.0%")
    assert not tags.risk and tags.event == "FOMC"


@pytest.mark.parametrize("title, event", [
    (FOMC_TODAY, "FOMC"),
    ("Jackson Hole: Fed chair speaks", "Fed chair"),
    ("US jobs report due Friday", "jobs report"),
    ("US CPI hotter than expected", "CPI"),
])
def test_scheduled_events_are_tagged(title, event):
    assert classify_headline(title).event == event


@pytest.mark.parametrize("title, sector", [
    ("Biotech stocks tumble as XBI falls", "biotech"),
    ("Bitcoin slides below $90,000", "crypto"),
    ("Oil prices jump as OPEC trims output", "energy"),
    ("Nvidia and chip stocks slide on export curbs", "semis"),
    ("EV makers cut prices as Tesla sales fall", "ev"),
    ("Cannabis stocks jump on rescheduling hopes", "cannabis"),
    ("Retail sales surprise as holiday shoppers spend", "retail"),
    ("Regional banks slump as lenders set aside more for losses", "banks"),
])
def test_sectors_are_inferred_from_keywords_only(title, sector):
    assert sector in classify_headline(title).sectors


def test_unfamiliar_sectors_and_generic_ai_mentions_infer_nothing():
    assert classify_headline("Widget maker announces layoffs").sectors == ()
    assert classify_headline("Apple unveils new iPhone with AI features").sectors == ()


def test_one_sectors_tape_is_sector_news_not_a_market_wide_selloff():
    assert not classify_headline("Biotech stocks tumble as XBI falls").risk
    assert classify_headline("Wall Street falls as biotech slumps").risk_label == "market selloff"


def test_mover_list_chatter_is_flagged():
    assert classify_headline("Top gainers and losers: stocks moving premarket").movers
    assert classify_headline("XYZ among biggest movers").movers
    assert not classify_headline("XYZ stock rises after earnings").movers


@pytest.mark.parametrize("value, sector", [
    ("Biotechnology", "biotech"), ("Oil & Gas", "energy"), ("Semiconductors", "semis"), ("financial_services", "banks"),
    ("widgets", None), ("", None), (None, None),
])
def test_normalize_sector_knows_only_the_modules_sectors(value, sector):
    assert normalize_sector(value) == sector


# --- parsing --------------------------------------------------------------------------------------------------

def test_parse_rss_keeps_dated_items_and_skips_the_rest():
    xml = _rss(("Fresh story", 10), ("A little ahead of the clock", -3), ("Far in the future", -30), ("No date", None))
    xml = xml.replace("</channel>", "<item><title>Bad date</title><pubDate>sometime last week</pubDate></item></channel>")
    items = parse_rss(xml, now=NOW)
    assert [item.title for item in items] == ["Fresh story", "A little ahead of the clock"]
    assert items[0].published == NOW - timedelta(minutes=10) and items[0].published.utcoffset() == timedelta(0)


def test_parse_rss_accepts_a_valid_feed_without_items():
    assert parse_rss(EMPTY_FEED, now=NOW) == []


def test_publisher_suffixes_are_stripped_so_they_cannot_feed_the_lexicons():
    xml = _rss(("Shares edge higher - Bankruptcy Watch", 5, "Bankruptcy Watch"), (f"{HAWKISH} - Reuters", 6, "Reuters"))
    raw, stripped = parse_rss(xml, now=NOW), parse_rss(xml, now=NOW, strip_publisher=True)
    assert [item.title for item in stripped] == ["Shares edge higher", HAWKISH]
    assert classify_headline(raw[0].title).catalyst < 0 and classify_headline(stripped[0].title).catalyst == 0


@pytest.mark.parametrize("text", [
    "", "   \n", None, "not xml at all", "<rss><channel><item><title>", "<html><body>Access denied</body></html>",
    '<!DOCTYPE rss [<!ENTITY lol "lol">]><rss version="2.0"><channel/></rss>',
], ids=["empty", "blank", "none", "text", "truncated", "html", "doctype"])
def test_parse_rss_rejects_empty_garbled_and_hostile_documents(text):
    with pytest.raises((ValueError, ElementTree.ParseError)):
        parse_rss(text, now=NOW)


def test_parse_rss_refuses_oversized_documents():
    with pytest.raises(ValueError):
        parse_rss("<rss>" + "x" * peaknews.MAX_FEED_BYTES + "</rss>", now=NOW)


def test_feed_urls():
    assert peaknews.yahoo_news_url("AAPL").endswith("?s=AAPL&region=US&lang=en-US")
    url = peaknews.google_news_url('Fed OR "interest rates"')
    assert url.startswith("https://news.google.com/rss/search?q=Fed+OR+%22interest+rates%22+when:2h&")
    assert "hl=en-US" in url and "gl=US" in url and len(peaknews.MACRO_QUERIES) <= 8


# --- scoring --------------------------------------------------------------------------------------------------

def test_recency_weight_halves_every_half_life():
    assert score_headlines([_item(DILUTION, 45)], NOW)[0].weight == pytest.approx(0.5)
    assert score_headlines([_item(DILUTION, 90)], NOW)[0].weight == pytest.approx(0.25)
    macro = score_headlines([_item(HAWKISH, 90)], NOW, half_life_min=peaknews.MACRO_HALF_LIFE_MIN,
                            max_age_min=peaknews.MACRO_MAX_AGE_MIN)
    assert macro[0].weight == pytest.approx(0.5)


def _kept(minutes_ago, **kwargs):
    return bool(score_headlines([_item("A neutral headline", minutes_ago)], NOW, **kwargs))


def test_items_past_the_cutoff_or_dated_in_the_future_are_dropped():
    macro = {"half_life_min": peaknews.MACRO_HALF_LIFE_MIN, "max_age_min": peaknews.MACRO_MAX_AGE_MIN}
    assert _kept(359) and not _kept(361)
    assert _kept(179, **macro) and not _kept(181, **macro)
    assert _kept(-4) and not _kept(-6)


def test_copies_of_one_story_count_once():
    copies = [_item(DILUTION + suffix, 12) for suffix in ("", "", " - Reuters", " | MarketWatch")]
    copies.append(_item(DILUTION.upper(), 12))
    assert len(score_headlines(copies, NOW)) == 1
    assert _signal(copies * 2, []) == _signal([_item(DILUTION, 12)], [])


def test_rephrased_stories_add_confidence_only_up_to_a_cap():
    stories = [DILUTION, "XYZ prices $15M stock offering at a steep discount",
               "XYZ share sale to dilute holders, files shelf registration"]
    one = _signal([_item(stories[0], 12)], [])
    three = _signal([_item(story, 12 + index) for index, story in enumerate(stories)], [])
    assert one.pressure < three.pressure <= 1.0
    assert three.pressure - one.pressure < 0.1 and three.freshness - one.freshness < 0.2


# --- build_signal ---------------------------------------------------------------------------------------------

def test_fresh_dilution_is_strongly_adverse_to_a_long_and_supports_a_short_less():
    long_, short = _signal([_item(DILUTION, 12)], []), _signal([_item(DILUTION, 12)], [], SHORT)
    assert long_.pressure > 0.8 and long_.freshness > 0.5 and long_.reasons == ("dilution news 12m ago",)
    assert short.pressure < 0 and abs(short.pressure) < long_.pressure
    assert short.reasons == long_.reasons


@pytest.mark.parametrize("own, macro", [
    ([_item(DILUTION, 12)], []),
    ([_item(CONTRACT, 10)], []),
    ([], [_item(RISK_OFF, 20)]),
    ([], [_item(RISK_ON, 20)]),
], ids=["dilution", "contract", "risk-off", "risk-on"])
def test_the_same_news_pushes_a_long_and_a_short_in_opposite_directions(own, macro):
    long_, short = _signal(own, macro), _signal(own, macro, SHORT)
    assert long_.pressure * short.pressure < 0
    assert long_.freshness == short.freshness and long_.reasons == short.reasons


def test_a_bullish_catalyst_only_mildly_supports_a_long_and_hurts_a_short():
    long_, short = _signal([_item(CONTRACT, 10)], []), _signal([_item(CONTRACT, 10)], [], SHORT)
    assert -0.5 < long_.pressure < 0 and short.pressure > 0.7


def test_risk_off_hurts_longs_and_mildly_helps_shorts_and_risk_on_is_the_reverse():
    off_long, off_short = _signal([], [_item(RISK_OFF, 20)]), _signal([], [_item(RISK_OFF, 20)], SHORT)
    on_long, on_short = _signal([], [_item(RISK_ON, 20)]), _signal([], [_item(RISK_ON, 20)], SHORT)
    assert off_long.pressure > 0.25 and -0.25 < off_short.pressure < 0
    assert on_short.pressure > 0.15 and -0.25 < on_long.pressure < 0
    assert off_long.reasons == ("risk-off macro 20m ago",) and on_short.reasons == ("risk-on macro 20m ago",)


def test_macro_alone_never_reads_as_decisive():
    pile = [_item(HAWKISH, 20), _item("Wall Street tumbles on Fed hike fears", 15),
            _item("Stocks plunge as yields spike and Treasury selloff deepens", 10), _item("Tariffs on China hit markets", 5)]
    assert 0.5 < _signal([], pile).pressure < 0.7


def test_symbol_news_dominates_the_macro_backdrop():
    macro = [_item(HAWKISH, 20)]
    macro_only = _signal([], macro).pressure
    fresh = {"own": _signal([_item(CONTRACT, 10)], []).pressure, "both": _signal([_item(CONTRACT, 10)], macro).pressure}
    assert math.atanh(fresh["both"]) == pytest.approx(math.atanh(fresh["own"]) + 0.5 * math.atanh(macro_only), abs=0.01)
    stale = {"own": _signal([_item(CONTRACT, 200)], []).pressure, "both": _signal([_item(CONTRACT, 200)], macro).pressure}
    assert math.atanh(stale["both"]) == pytest.approx(math.atanh(stale["own"]) + math.atanh(macro_only), abs=0.01)


def test_scheduled_event_risk_is_a_small_adverse_nudge_in_both_directions():
    macro = [_item(FOMC_TODAY, 30)]
    long_, short = _signal([], macro), _signal([], macro, SHORT)
    assert long_ == short and 0 < long_.pressure <= 0.3 and long_.reasons == ("FOMC today",)


def test_event_reasons_name_the_lean_and_old_events_are_ignored():
    hawkish = _signal([], [_item("FOMC: Fed holds rates, Powell hawkish on inflation", 30)])
    assert "FOMC today (hawkish)" in hawkish.reasons
    assert "CPI today (hot)" in _signal([], [_item("US CPI hotter than expected", 30)]).reasons
    assert _signal([], [_item(FOMC_TODAY, 150)]) == NewsSignal()


def test_freshness_decays_with_age_while_pressure_keeps_the_severity():
    fresh, older, old = (_signal([_item(DILUTION, minutes)], []) for minutes in (12, 60, 150))
    assert fresh.pressure == older.pressure == old.pressure
    assert fresh.freshness > older.freshness > old.freshness > 0
    assert older.freshness == pytest.approx(fresh.freshness * 0.5 ** ((60 - 12) / 45), rel=0.02)
    assert _signal([], [_item(HAWKISH, 20)]).freshness > _signal([], [_item(HAWKISH, 120)]).freshness > 0


def test_conflicting_evidence_lowers_pressure_and_freshness():
    clean = _signal([_item(DILUTION, 12)], [])
    mixed = _signal([_item(DILUTION, 12), _item("FDA approves XYZ's drug", 12)], [])
    assert abs(mixed.pressure) < 0.1 and mixed.freshness < 0.5 * clean.freshness
    assert mixed.reasons[0] == "mixed news signals"
    agree = _signal([_item(DILUTION, 12)], [_item(RISK_OFF, 20)])
    disagree = _signal([_item(DILUTION, 12)], [_item(RISK_ON, 20)])
    assert disagree.freshness < agree.freshness


def test_sector_headlines_apply_only_to_the_requested_sector():
    given = _signal([], BIOTECH_TAPE, sector="biotech")
    assert given.pressure > 0.2 and given.reasons == ("biotech sector news (weak)",)
    assert _signal([], BIOTECH_TAPE, sector="Biotechnology") == given
    for other in ("ev", "widgets", "", None):
        assert _signal([], BIOTECH_TAPE, sector=other) == NewsSignal()


def test_strong_sector_news_is_mild_support_for_a_long_and_adverse_for_a_short():
    strong = [_item("Biotech stocks surge as XBI rallies", 10), _item("Biotech deal wave lifts shares, sector gains", 20)]
    long_, short = _signal([], strong, sector="biotech"), _signal([], strong, SHORT, sector="biotech")
    assert -0.3 < long_.pressure < 0 < 0.2 < short.pressure
    assert long_.reasons == ("biotech sector news (strong)",)


def test_an_inferred_sector_needs_agreement_and_counts_half():
    own = [_item("XYZ biotech trial data due", 30), _item("Why biotech XYZ jumped", 40)]
    given, inferred = _signal([], BIOTECH_TAPE, sector="biotech"), _signal(own, BIOTECH_TAPE)
    assert 0 < inferred.pressure < given.pressure
    assert math.atanh(inferred.pressure) == pytest.approx(0.5 * math.atanh(given.pressure), abs=0.01)
    assert _signal(own[:1], BIOTECH_TAPE) == NewsSignal()
    stray = own + [_item(f"XYZ headline number {index} with nothing to flag", 50 + index) for index in range(3)]
    assert _signal(stray, BIOTECH_TAPE) == NewsSignal()


def test_movers_chatter_naming_the_symbol_is_a_small_adverse_nudge():
    macro = [_item("Top gainers today: XYZ, ABC and DEF jump premarket", 15)]
    long_, short = _signal([], macro, symbol="xyz"), _signal([], macro, SHORT, symbol="XYZ")
    assert long_ == short and 0 < long_.pressure < 0.2 and long_.reasons == ("named in movers lists",)
    assert _signal([], macro, symbol="QQQQ") == NewsSignal() and _signal([], macro) == NewsSignal()
    assert _signal([_item("XYZ among biggest movers", 10)], []).reasons == ("named in movers lists",)


def test_a_peers_press_release_in_the_symbols_feed_is_ignored():
    acme = [_item("Acme Corp. Announces Pricing of $20 Million Public Offering (NASDAQ: ACME)", 12)]
    assert _signal(acme, [], symbol="XYZ") == NewsSignal()
    assert _signal(acme, [], symbol="ACME").pressure > 0.8


@pytest.mark.parametrize("direction", [LONG, SHORT])
def test_output_stays_bounded_under_a_flood_of_headlines(direction):
    own = [_item(f"Firm{i} Corp{i} halts trading, files for bankruptcy after public offering", 5 + i % 7) for i in range(60)]
    macro = [_item(f"Wall Street tumbles{i} as Fed hike fears grow{i}; war escalates in Iran{i} ahead of FOMC decision{i}",
                   3 + i % 9) for i in range(60)]
    macro += [_item("Top gainers today: XYZ jumps premarket", 5)] + BIOTECH_TAPE
    signal = _signal(own, macro, direction, sector="biotech", symbol="XYZ")
    assert isinstance(signal, NewsSignal)
    assert -1.0 <= signal.pressure <= 1.0 and 0.0 <= signal.freshness <= 1.0
    assert 1 <= len(signal.reasons) <= 4 and all(0 < len(reason) <= 60 for reason in signal.reasons)
    assert signal.pressure > 0.9 if direction == LONG else signal.pressure < 0


@pytest.mark.parametrize("own, macro", [
    ([], []),
    ([_item(DILUTION, 7 * 60)], []),
    ([_item(DILUTION, -30)], []),
    ([_item("Apple unveils new iPhone with AI features", 10)], []),
    ([], [_item(HAWKISH, 4 * 60)]),
], ids=["nothing", "stale", "future", "no-evidence", "stale-macro"])
def test_no_usable_news_is_exactly_neutral(own, macro):
    assert _signal(own, macro) == NewsSignal() == NewsSignal(0.0, 0.0, ())


@pytest.mark.parametrize("direction", ["flat", "", None])
def test_an_unknown_direction_is_neutral(direction):
    assert _signal([_item(DILUTION, 12)], [], direction) == NewsSignal()


# --- service --------------------------------------------------------------------------------------------------

def test_service_builds_the_signal_from_canned_feeds_and_caches_it():
    service, feed, _ = _service({"yahoo:XYZ": _rss((DILUTION, 12)), "fed": _rss((HAWKISH, 20, "Reuters"))})
    signal = service.signal("XYZ", "long")
    assert isinstance(signal, NewsSignal) and signal.pressure > 0.8
    assert signal.reasons[0] == "dilution news 12m ago"
    assert len(feed.calls) == 5 and feed.count("yahoo") == 1  # one Yahoo request plus the four macro queries
    assert service.signal("xyz", "LONG") == signal and len(feed.calls) == 5
    assert service.status()["headlines"] == {"symbol": 1, "macro": 1, "sector": 0}


def test_a_requested_sector_is_fetched_once_and_gated():
    service, feed, _ = _service({"sector:biotech": _rss(("Biotech stocks tumble as XBI falls", 10),
                                                       ("Biotech funding drought deepens, shares slide", 20))})
    signal = service.signal("XYZ", "long", sector="biotech")
    assert signal.reasons == ("biotech sector news (weak)",) and signal.pressure > 0.2
    service.signal("XYZ", "long", sector="biotech")
    assert feed.count("sector:biotech") == 1 and len(feed.calls) == 6
    assert service.signal("XYZ", "long", sector="ev") == NewsSignal() and feed.count("sector:ev") == 1


def test_a_failing_feed_degrades_to_neutral_and_never_raises():
    service, feed, _ = _service({key: RuntimeError("boom") for key in ("yahoo:XYZ", "fed", "inflation", "world", "movers")})
    assert service.signal("XYZ", "long") == NewsSignal() and service.signal("XYZ", "short") == NewsSignal()
    status = service.status()
    assert status["headlines"] == {"symbol": 0, "macro": 0, "sector": 0}
    assert status["failing"]["yahoo:XYZ"] == "RuntimeError: boom" and len(status["failing"]) == 5


def test_a_failing_source_is_not_retried_before_the_backoff_expires_and_recovers_after():
    service, feed, clock = _service({"yahoo:XYZ": RuntimeError("boom")}, backoff=300.0)
    for _ in range(3):
        assert service.signal("XYZ", "long") == NewsSignal()
        clock.advance(60)
    assert feed.count("yahoo") == 1
    feed.routes["yahoo:XYZ"] = _rss((DILUTION, 12))
    clock.advance(130)
    assert service.signal("XYZ", "long").pressure > 0.8 and feed.count("yahoo") == 2
    assert service.status()["failing"] == {}


def test_each_scope_refreshes_only_after_its_own_ttl():
    service, feed, clock = _service({"yahoo:XYZ": _rss((DILUTION, 12))}, symbol_ttl=120.0, macro_ttl=900.0)
    service.signal("XYZ", "long")
    clock.advance(100)
    service.signal("XYZ", "long")
    assert len(feed.calls) == 5
    clock.advance(30)
    service.signal("XYZ", "long")
    assert feed.count("yahoo") == 2 and len(feed.calls) == 6
    clock.advance(800)
    service.signal("XYZ", "long")
    assert feed.count("yahoo") == 3 and len(feed.calls) == 11  # the four macro queries refreshed together


def test_a_source_that_starts_failing_drops_its_cached_evidence_until_it_recovers():
    service, feed, clock = _service({"yahoo:XYZ": _rss((DILUTION, 12))})
    assert service.signal("XYZ", "long").pressure > 0.8
    feed.routes["yahoo:XYZ"] = ConnectionError("down")
    clock.advance(130)
    assert service.signal("XYZ", "long") == NewsSignal() and "yahoo:XYZ" in service.status()["failing"]
    feed.routes["yahoo:XYZ"] = _rss((DILUTION, 12))
    clock.advance(301)
    assert service.signal("XYZ", "long").pressure > 0.8


def test_garbled_empty_and_non_rss_responses_mark_the_source_failing():
    routes = {"yahoo:XYZ": "<rss><channel><item><title>", "fed": "", "inflation": "<html>blocked</html>", "world": None}
    service, _, _ = _service(routes)
    assert service.signal("XYZ", "long") == NewsSignal()
    assert set(service.status()["failing"]) == {"yahoo:XYZ", "google:fed", "google:inflation", "google:world"}


def test_future_dated_and_undated_items_are_ignored_without_failing_the_source():
    service, _, _ = _service({"yahoo:XYZ": _rss((DILUTION, -10), ("XYZ files a shelf registration", None))})
    assert service.signal("XYZ", "long") == NewsSignal()
    status = service.status()
    assert status["failing"] == {} and status["headlines"]["symbol"] == 0


@pytest.mark.parametrize("symbol, direction", [("", "long"), (None, "long"), ("a b", "long"), ("XYZ", "sideways"),
                                               ("XYZ", None)])
def test_unusable_requests_are_neutral_and_cost_no_fetch(symbol, direction):
    service, feed, _ = _service({"yahoo:XYZ": _rss((DILUTION, 12))})
    assert service.signal(symbol, direction) == NewsSignal() and feed.calls == []


def test_status_reports_counts_ages_and_failures():
    service, _, clock = _service({"yahoo:XYZ": _rss((DILUTION, 12), (CONTRACT, 30)), "fed": RuntimeError("boom")})
    service.signal("XYZ", "long")
    clock.advance(30)
    status = service.status()
    assert status["headlines"] == {"symbol": 2, "macro": 0, "sector": 0}
    assert status["refresh_age_s"]["yahoo:XYZ"] == 30.0 and status["refresh_age_s"]["google:fed"] is None
    assert status["failing"] == {"google:fed": "RuntimeError: boom"}
    assert status["symbols"] == ["XYZ"] and status["in_flight"] == []


def test_the_symbol_cache_stays_bounded():
    service, _, clock = _service()
    for index in range(peaknews.MAX_TRACKED_SYMBOLS + 10):
        clock.advance(1)
        service.signal(f"S{index}", "long")
    assert len(service.status()["symbols"]) <= peaknews.MAX_TRACKED_SYMBOLS


def test_now_provider_dates_the_headlines_and_a_broken_one_falls_back_to_the_clock():
    eastern = timezone(timedelta(hours=-5))
    later = (NOW + timedelta(minutes=48)).astimezone(eastern)
    routes = {"yahoo:XYZ": _rss((DILUTION, 12))}
    service, _, _ = _service(routes, now_provider=lambda: later)
    assert service.signal("XYZ", "long") == build_signal([_item(DILUTION, 12)], [], LONG, later, symbol="XYZ")
    assert service.signal("XYZ", "long").reasons == ("dilution news 60m ago",)

    def broken():
        raise RuntimeError("no clock")

    service, _, _ = _service(routes, now_provider=broken)
    assert service.signal("XYZ", "long").reasons == ("dilution news 12m ago",)


def test_background_mode_never_waits_for_the_feed_and_runs_one_refresh_per_scope():
    feed = GatedFeed({"yahoo:XYZ": _rss((DILUTION, 12))})
    service = PeakNewsService(fetch_text=feed, clock=Clock(), background=True)
    try:
        started = time.monotonic()
        assert service.signal("XYZ", "long") == NewsSignal()
        assert time.monotonic() - started < 1.0
        assert feed.entered.acquire(timeout=2.0) and feed.entered.acquire(timeout=2.0)  # Yahoo and the first macro query
        assert service.signal("XYZ", "long") == NewsSignal()
        assert not feed.entered.acquire(timeout=0.2)  # polling again started no second refresh
        assert service.status()["in_flight"] == ["macro", "symbol:XYZ"]
    finally:
        feed.gate.set()
    assert service.wait_idle(5.0)
    assert service.signal("XYZ", "long").pressure > 0.8 and feed.count("yahoo") == 1


def test_background_failures_are_swallowed_and_recorded():
    feed = Feed({"yahoo:XYZ": RuntimeError("boom")})
    service = PeakNewsService(fetch_text=feed, clock=Clock(), background=True)
    assert service.signal("XYZ", "long") == NewsSignal()
    assert service.wait_idle(5.0)
    assert service.status()["failing"] == {"yahoo:XYZ": "RuntimeError: boom"}
    assert service.signal("XYZ", "long") == NewsSignal()


def test_concurrent_callers_get_consistent_answers():
    feed = Feed({"yahoo:XYZ": _rss((DILUTION, 12))})
    service = PeakNewsService(fetch_text=feed, clock=Clock(), background=True)
    results, errors = [], []

    def worker():
        try:
            results.extend(service.signal("XYZ", "long") for _ in range(50))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5.0)
    assert service.wait_idle(5.0) and not errors and len(results) == 400
    assert all(result == NewsSignal() or result.pressure > 0.8 for result in results)
    assert feed.count("yahoo") == 1 and service.signal("XYZ", "long").pressure > 0.8


# --- fetch_url_text -------------------------------------------------------------------------------------------

class _Reply:
    def __init__(self, chunks, status=200, content_type="", encoding=None):
        self.chunks, self.status, self.encoding = chunks, status, encoding
        self.headers = {"content-type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def raise_for_status(self):
        if self.status >= 400:
            raise requests.HTTPError(f"HTTP {self.status}")

    def iter_content(self, chunk_size=1):
        yield from self.chunks


def _patch_get(monkeypatch, reply):
    seen = {}

    def fake_get(url, **kwargs):
        seen.update(kwargs, url=url)
        return reply

    monkeypatch.setattr(peaknews.requests, "get", fake_get)
    return seen


def test_fetch_url_text_sends_the_user_agent_and_a_timeout(monkeypatch):
    seen = _patch_get(monkeypatch, _Reply([b"<rss>", b"</rss>"]))
    assert fetch_url_text("https://example.test/feed", 2.5) == "<rss></rss>"
    assert seen["timeout"] == 2.5 and seen["stream"] is True and "User-Agent" in seen["headers"]


def test_fetch_url_text_rejects_http_errors_and_oversized_bodies(monkeypatch):
    _patch_get(monkeypatch, _Reply([b"nope"], status=503))
    with pytest.raises(requests.HTTPError):
        fetch_url_text("https://example.test/feed", 1.0)
    _patch_get(monkeypatch, _Reply([b"x" * 100_000] * 6))
    with pytest.raises(ValueError):
        fetch_url_text("https://example.test/feed", 1.0)


def test_fetch_url_text_trusts_only_an_explicit_charset(monkeypatch):
    latin = "caf\u00e9".encode("iso-8859-1")
    _patch_get(monkeypatch, _Reply([latin], content_type="text/xml; charset=iso-8859-1", encoding="iso-8859-1"))
    assert fetch_url_text("https://example.test/feed", 1.0) == "caf\u00e9"
    # requests guesses ISO-8859-1 for text/* without a charset, which would garble a UTF-8 feed
    _patch_get(monkeypatch, _Reply(["caf\u00e9".encode("utf-8")], content_type="text/xml", encoding="ISO-8859-1"))
    assert fetch_url_text("https://example.test/feed", 1.0) == "caf\u00e9"


# --- integration with the peak detector ------------------------------------------------------------------------

def _analysis(breadth, technical):
    return peak.PeakAnalysis(direction=LONG, run_percent=5.0, giveback_percent=1.5, giveback_fraction=0.3,
                             evaluated=True, available=100.0, technical=technical, breadth=breadth,
                             reasons=("gave back 30% of the run",))


def test_adverse_news_can_lift_a_borderline_score_over_the_threshold():
    news = _signal([_item(DILUTION, 12)], [])
    plain, lifted = peak.judge_peak(_analysis(3, 58.0)), peak.judge_peak(_analysis(3, 58.0), news=news)
    assert not plain.signal and lifted.signal and lifted.news_points > 4.0
    assert "news: dilution news 12m ago" in lifted.reasons


def test_supportive_news_can_delay_an_exit_but_never_cancel_a_decisive_one():
    news = _signal([_item(CONTRACT, 10)], [])
    assert peak.judge_peak(_analysis(3, 63.0)).signal
    delayed = peak.judge_peak(_analysis(3, 63.0), news=news)
    assert not delayed.signal and -3.0 < delayed.news_points < 0
    decisive = peak.judge_peak(_analysis(3, 80.0), news=NewsSignal(-1.0, 1.0, ("max support",)))
    assert decisive.signal and decisive.decisive


@pytest.mark.parametrize("breadth", [0, 1, 2])
def test_news_alone_never_produces_a_signal(breadth):
    news = _signal([_item(DILUTION, 5)], [_item(HAWKISH, 5), _item(FOMC_TODAY, 5)])
    reading = peak.judge_peak(_analysis(breadth, 60.0), news=news)
    assert not reading.signal
    assert reading.news_points == 0.0 if breadth == 0 else reading.news_points > 4.0
