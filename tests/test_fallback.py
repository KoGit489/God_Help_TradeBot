"""Live and recorded paths share fixed, causal fallback rules in both directions."""

from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal

import pytest
import recorded_days as rd

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.fallback import FallbackEngine, phase
from god_help_tradebot.paper import Quote
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.selection_signals import SELECTION_RULES

CONFIG = regular_session_strategy(BotConfig())
DAY = date(2025, 11, 28)  # early close
BELL = rd.at(DAY, "09:30:00")


def at(minute):
    return BELL + timedelta(minutes=minute)


def snap(price, minute, symbol="ABC", **updates):
    s = MarketSnapshot(symbol, price, (price - 10) * 10, 200_000 + 10_000 * minute, 100_000,
                       price - .01, price + .01, 8., 12., open_price=10, previous_close=10)
    return replace(s, **updates)


@pytest.mark.parametrize("minute,expected", [
    (-1, "closed"), (0, "observation"), (14, "observation"), (15, "competition"),
    (59, "competition"), (60, "relaxed"), (89, "relaxed"), (90, "mandatory"),
    (208, "mandatory"), (209, "closed"), (210, "closed"),
])
def test_market_relative_phases(minute, expected):
    assert phase(at(minute)) == expected
    assert phase(at(minute) + timedelta(days=1)) == "closed"
    with pytest.raises(ValueError):
        phase(at(minute).replace(tzinfo=None))


@pytest.mark.parametrize("sign,side", [(1, "long"), (-1, "short")])
@pytest.mark.parametrize("strategy,prices", [
    ("continuation", [(13, .01), (14, .08), (15, .18)]),
    ("reversal", [(13, -.5), (14, -.4), (15, -.1)]),
    ("breakout", [(3, 0), (6, .3), (10, .1), (13, .15), (14, .2), (15, .4)]),
])
def test_mirrored_patterns_and_causal_evidence(sign, side, strategy, prices):
    engine = FallbackEngine()
    for minute, move in prices:
        ranked = engine.rank([snap(10 + move * sign, minute)], at(minute), CONFIG)
        if minute < 15:
            assert not ranked and all(p.strategy == "paradox" for p in engine.shadow)
    pick, = ranked
    assert (pick.symbol, pick.side, pick.strategy) == ("ABC", side, strategy)
    assert pick.profile == f"fallback_{strategy}_{side}"
    assert pick in engine.shadow and 0 < pick.score <= 1
    e = pick.evidence
    assert e["volume_pulse"] == pytest.approx(1) and sign * e["trend"] > 0
    assert sign * (pick.snapshot.price - e["interval_vwap_proxy"]) > 0
    if strategy == "breakout":
        edge = e["opening_high" if sign > 0 else "opening_low"]
        assert edge == 10 + sign * .3  # current tick never extends the opening reference
    # Re-reading a poll gives the same pick, and no stale or prior-session tape can qualify.
    assert engine.rank([pick.snapshot], at(15), CONFIG) == ranked
    assert not engine.rank([pick.snapshot], at(14), CONFIG)
    assert not engine.rank([pick.snapshot], at(15) + timedelta(days=3), CONFIG)


def test_paradox_is_a_diagnostic_only_and_reversal_needs_an_actual_turn():
    engine = FallbackEngine()
    for minute in range(13, 17):
        batch = [snap(10 - sign * minute / 20, minute, name) for sign, name in ((1, "DOWN"), (-1, "UP"))]
        assert not engine.rank(batch, at(minute), CONFIG)
    assert {(p.symbol, p.side, p.strategy) for p in engine.shadow} == {
        ("DOWN", "long", "paradox"), ("UP", "short", "paradox")}


@pytest.mark.parametrize("volumes,minutes", [
    ((0, 0, 0), (13, 14, 15)), ((101, 103, 103), (13, 14, 15)),
    ((101, 110, 105), (13, 14, 15)), ((101, 110, 119), (7, 14, 15)),
    ((101, 110, 111), (13, 14, 15)),
])
def test_stale_sparse_reset_or_weak_volume_is_not_a_confirmed_pattern(volumes, minutes):
    engine = FallbackEngine()
    for i, (v, m) in enumerate(zip(volumes, minutes)):
        assert not engine.rank([snap(10 + i / 10, m, volume=v * 1000)], at(m), CONFIG)


def test_carrying_a_price_forward_or_revising_it_without_volume_cannot_make_a_signal():
    engine = FallbackEngine()
    for i in range(3):
        engine.observe([snap(10 + i / 10, i + 13)], at(i + 13))
    assert not engine.rank([snap(10.3, 15)], at(15.5), CONFIG)
    assert not engine.rank([snap(10.2, 15)], at(16), CONFIG)
    for minute in range(17, 22):
        assert not engine.rank([snap(10.2, 15)], at(minute), CONFIG)
    assert not engine.rank([snap(10.25, 22)], at(22), CONFIG)


def test_matched_volume_requires_verified_timestamps_and_relaxation_only_later():
    def decide(start, stamp):
        engine = FallbackEngine()
        for i in range(3):
            minute = start + i
            batch = [snap(10 + i / 10, minute, average_volume=1_200_000, selection_rules=SELECTION_RULES,
                          same_time_relative_volume=10, selection_asof=stamp, selection_history_days=3)]
            ranked = engine.rank(batch, at(minute), CONFIG)
        return ranked
    assert not decide(13, at(20).isoformat())
    assert decide(13, at(15).isoformat())[0].evidence["matched_volume"] == 10
    assert decide(73, at(80).isoformat())[0].evidence["matched_volume"] is None


def test_mandatory_tier_keeps_daily_participation_without_synthetic_books_or_reversing_the_side():
    engine = FallbackEngine()
    neutral = snap(10, 90, "EVEN", volume=1, average_volume=0, live_quote_available=False)
    weak = snap(9, 90, "DOWN")
    assert not engine.rank([neutral, weak], at(89), CONFIG)
    ranked = engine.rank([neutral, weak, snap(10, 90, "BAD", volume=0)], at(90), CONFIG)
    assert [(p.symbol, p.strategy, p.side) for p in ranked] == [
        ("DOWN", "participation", "short"), ("EVEN", "participation", "long")]
    assert all(p.side == "long" for p in engine.rank([weak, neutral], at(91), CONFIG, allow_shorts=False))
    assert not engine.rank([weak, neutral], at(91), replace(CONFIG, allow_fallback=False))
    assert not engine.rank([weak, replace(weak, price=10)], at(91), CONFIG)
    assert not engine.rank([weak, neutral], at(209), CONFIG)


def test_execution_ranking_is_deterministic_and_uses_both_depth_sides():
    engine = FallbackEngine()
    ranked = engine.rank([snap(10, 90, sym) for sym in ("F", "A")], at(90), CONFIG, level=4)
    pick, other = ranked
    assert pick.symbol == "A" and pick.evidence["review_level"] == 4
    book = Quote("A", Decimal("9.99"), Decimal("10.01"), Decimal(10),
                 Decimal(10000), Decimal(10000), asof=at(90))
    score = pick.execution_score(book)
    assert score > pick.execution_score(replace(book, ask_volume=Decimal(1)))
    assert score > pick.execution_score(replace(book, bid_volume=Decimal(1)))
    assert score > pick.execution_score(replace(book, ask=Decimal(12))) > other.execution_score(book)
