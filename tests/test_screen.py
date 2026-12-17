from dataclasses import replace

import pytest

from god_help_tradebot import BotConfig, MarketSnapshot, screen_candidates
from god_help_tradebot.screen import (
    explosive_score,
    fallback_read_score,
    rank_opening_profiles,
    screen_fade_candidates,
    screen_loser_candidates,
    screen_prepop_candidates,
)


def snapshot(symbol: str, change: float, relative_volume: float, spread: float) -> MarketSnapshot:
    price = 2.00
    return MarketSnapshot(
        symbol=symbol,
        price=price,
        change_percent=change,
        volume=int(100_000 * relative_volume),
        average_volume=100_000,
        bid=price - (price * spread / 200),
        ask=price + (price * spread / 200),
        day_low=1.50,
        day_high=2.125,
    )


def test_screen_filters_and_ranks_candidates() -> None:
    ranked = screen_candidates(
        [
            snapshot("LOWVOL", 15, 1.5, 0.2),
            snapshot("LEADER", 12, 6, 0.2),
            snapshot("WIDE", 25, 8, 2.0),
        ],
        BotConfig(),
    )

    assert [candidate.snapshot.symbol for candidate in ranked] == ["LEADER"]
    assert ranked[0].score > 0


def test_screen_rejects_overextended_move() -> None:
    ranked = screen_candidates([snapshot("EXTENDED", 41, 10, 0.2)], BotConfig())

    assert ranked == []


def test_fallback_compares_natural_directions_and_keeps_valid_wide_books():
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig())
    bull = snapshot("UP", 2, 2, 12)
    bear = snapshot("DOWN", -2, 2, 12)
    assert fallback_read_score(bull, config) == explosive_score(bull, "long")
    assert fallback_read_score(bear, config) == explosive_score(bear, "short")
    assert fallback_read_score(bear, config) < fallback_read_score(bull, config)
    for invalid in (dict(change_percent=0), dict(change_percent=float("nan")), dict(volume=49_999),
                    dict(day_low=3), dict(ask=float("inf")), dict(average_volume=-1)):
        assert fallback_read_score(replace(bear, **invalid), config) is None


def test_band_momentum_rewards_confirmable_continuation_not_just_a_large_gap():
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig())
    runner = replace(snapshot("RUN", 55, 8, 5), previous_close=1.29, open_price=1.75)
    alternatives = [
        replace(runner, symbol="GAP", open_price=2.05),
        replace(runner, symbol="NOOPEN", open_price=None),
        replace(runner, symbol="OFFHIGH", day_high=3),
        replace(runner, symbol="THIN", average_volume=runner.volume),
    ]
    assert [r.snapshot.symbol for r in screen_candidates([*alternatives, runner], config)] == ["RUN"]


def test_bearish_continuation_has_the_same_chase_limit_and_bonus_as_a_long():
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig())
    runner = replace(snapshot("DOWN", -55, 8, 5), previous_close=4.44, open_price=2.25,
                     day_low=1.875, day_high=2.5)
    alternatives = [
        replace(runner, symbol="BOUNCE", open_price=1.95),
        replace(runner, symbol="NOOPEN", open_price=None),
        replace(runner, symbol="OFFLOW", day_low=1.75),
        replace(runner, symbol="THIN", average_volume=runner.volume),
    ]
    found, = screen_loser_candidates([*alternatives, runner], config)
    assert found.snapshot == runner
    assert found.score == pytest.approx(explosive_score(runner, "short") + 0.05)
    ordinary = replace(runner, open_price=None, change_percent=-config.momentum_max_change_percent)
    assert screen_loser_candidates([ordinary], config)
    assert not screen_loser_candidates([replace(ordinary, change_percent=ordinary.change_percent - 0.01)], config)


def test_opening_rank_uses_the_same_reach_evidence_and_observed_direction_on_all_profiles():
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig())
    up = replace(snapshot("UP", 12, 8, 5), open_price=1.9)
    coil = replace(snapshot("COIL", 1, 8, 5), open_price=1.9, day_high=3)
    down = replace(snapshot("DOWN", -12, 8, 5), open_price=2.1, day_high=3)
    fade = replace(snapshot("FADE", 12, 8, 5), open_price=2.1, day_high=3)
    raw = [up, coil, down, fade]
    assert not rank_opening_profiles(raw, config)
    profiles = rank_opening_profiles(raw, config, require_reach=False)
    assert {p.profile for p in profiles} == {"momentum", "prepop", "loser", "fade"}
    ready = [replace(s, prior_session_range=25, premarket_range=30) for s in raw]
    ranked = rank_opening_profiles(ready, config)
    assert [p.profile for p in ranked] == [p.profile for p in profiles]
    assert [p.candidate.score for p in ranked] == sorted((p.candidate.score for p in profiles), reverse=True)
    assert {p.profile for p in rank_opening_profiles(ready, config, allow_shorts=False)} == {"momentum", "prepop"}
    for values in (dict(prior_session_range=24.9), dict(premarket_range=29.9)):
        assert not rank_opening_profiles([replace(s, **values) for s in ready], config)
    reversed_reads = [replace(s, open_price=2.1 if s.symbol in ("UP", "COIL") else 1.9) for s in ready]
    # A +12% gainer now rising from the open can still be a long, never a fade.
    assert [(p.candidate.snapshot.symbol, p.profile) for p in rank_opening_profiles(reversed_reads, config)] == [
        ("FADE", "momentum")]
    for invalid in (dict(day_low=2, day_high=2), dict(day_low=2.01), dict(average_volume=fade.volume)):
        assert not screen_fade_candidates([replace(fade, **invalid)], config)
        assert not screen_loser_candidates([replace(down, **invalid)], config)


@pytest.mark.parametrize("screen,change,high", [
    (screen_candidates, 10, 2.125), (screen_prepop_candidates, 2, 3),
    (screen_fade_candidates, 30, 3), (screen_loser_candidates, -10, 3),
])
def test_installed_screens_allow_wide_spreads_but_still_require_valid_books(screen, change, high):
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig(max_spread_percent=0.3))
    wide = replace(snapshot("WIDE", change, 8, 40), day_high=high)
    crossed = replace(wide, symbol="CROSSED", bid=wide.ask, ask=wide.bid)
    missing_bid = replace(wide, symbol="NOBID", bid=0)
    assert [item.snapshot.symbol for item in screen([wide, crossed, missing_bid], config)] == ["WIDE"]
    assert not screen([wide], replace(config, spread_cap_enabled=True))
    tight = replace(wide, bid=1.99, ask=2.01)
    assert explosive_score(tight) > explosive_score(wide)


@pytest.mark.parametrize("direction, prior, continuing_open, reversing_open", [
    ("long", 1.8, 1.81, 2.10), ("short", 2.2, 2.19, 1.9),
])
def test_explosive_score_favors_follow_through_over_a_gap_reversal(direction, prior, continuing_open, reversing_open):
    base = snapshot("TEST", 10, 8, 0.2)
    continuation = replace(base, open_price=continuing_open, previous_close=prior)
    gap_only = replace(continuation, open_price=base.price)
    reversal = replace(continuation, open_price=reversing_open)
    assert explosive_score(continuation, direction) > explosive_score(gap_only, direction)
    assert explosive_score(gap_only, direction) > explosive_score(reversal, direction)
    assert explosive_score(replace(continuation, previous_close=float("nan")), direction) == explosive_score(base, direction)


def test_overnight_and_extended_change_support_directional_ranking() -> None:
    base = snapshot("TEST", 10, 8, 4)
    bullish_tape = replace(base, overnight_change_ratio=20.0, extended_change_ratio=15.0)
    bearish_tape = replace(base, overnight_change_ratio=-20.0, extended_change_ratio=-15.0)
    assert explosive_score(bullish_tape, "long") > explosive_score(base, "long")
    assert explosive_score(bearish_tape, "short") > explosive_score(base, "short")
    assert explosive_score(bearish_tape, "long") < explosive_score(base, "long")


def test_snapshot_metrics_are_transparent() -> None:
    candidate = snapshot("TEST", 10, 4, 0.5)

    assert candidate.relative_volume == 4
    assert candidate.spread_percent == 0.5
    assert candidate.range_position == 0.8


def test_missing_quote_fallback_is_not_treated_as_zero_spread():
    base = snapshot("LIVE", 10, 4, 0.2)
    fallback = replace(base, symbol="FALLBACK", bid=base.price, ask=base.price, live_quote_available=False)

    ranked = screen_candidates([fallback, base], BotConfig())

    assert fallback.spread_percent == float("inf")
    assert {candidate.snapshot.symbol for candidate in ranked} == {"LIVE", "FALLBACK"}
    assert ranked[0].snapshot.symbol == "LIVE"
    assert next(candidate.score for candidate in ranked if candidate.snapshot.symbol == "FALLBACK") < ranked[0].score


# --- Explosive-potential ranking (same requirements, better leaderboard) ------


def _explosive_snap(symbol: str, change: float, rvol: float, range_position: float, price: float = 3.00) -> MarketSnapshot:
    """Snapshot with controlled rvol/range position and a tight 0.4% spread."""
    low = price - 0.10
    high = low + (0.10 / range_position) if range_position > 0 else low
    half_spread = price * 0.002
    return MarketSnapshot(
        symbol=symbol,
        price=price,
        change_percent=change,
        volume=int(100_000 * rvol),
        average_volume=100_000,
        bid=price - half_spread,
        ask=price + half_spread,
        day_low=low,
        day_high=high,
    )


def test_explosive_ranking_prefers_volume_surge_pressing_the_high() -> None:
    slow = _explosive_snap("SLOW", change=8, rvol=3, range_position=0.5)
    fast = _explosive_snap("FAST", change=15, rvol=12, range_position=0.9)

    ranked = screen_candidates([slow, fast], BotConfig())

    assert ranked[0].snapshot.symbol == "FAST"
    assert ranked[0].score > ranked[1].score


def test_explosive_score_is_direction_aware() -> None:
    pressing_high = _explosive_snap("UP", change=10, rvol=8, range_position=0.9)
    pinned_low = _explosive_snap("DOWN", change=10, rvol=8, range_position=0.1)

    assert explosive_score(pressing_high, "long") > explosive_score(pinned_low, "long")
    assert explosive_score(pinned_low, "short") > explosive_score(pressing_high, "short")


def test_loser_profile_ranks_most_explosive_slide_first() -> None:
    drifting = _explosive_snap("MEH", change=-5, rvol=2.5, range_position=0.35)
    collapsing = _explosive_snap("DROP", change=-18, rvol=9, range_position=0.05)

    ranked = screen_loser_candidates([drifting, collapsing], BotConfig())

    assert ranked[0].snapshot.symbol == "DROP"


def test_explosive_but_disqualified_still_gets_filtered() -> None:
    # Same pricing requirements: a $21 stock is over max_symbol_price no matter
    # how explosive it looks.
    too_expensive = _explosive_snap("RICH", change=30, rvol=20, range_position=0.95, price=21.00)

    assert screen_candidates([too_expensive], BotConfig()) == []


def test_price_range_is_inclusive_one_to_twenty_for_all_profiles() -> None:
    config = BotConfig(allow_shorts=True)
    cases = (
        (screen_candidates, 5, 5, 0.5),
        (screen_prepop_candidates, 1, 5, 0.4),
        (screen_fade_candidates, 15, 8, 0.2),
        (screen_loser_candidates, -5, 5, 0.2),
    )
    for profile, change, rvol, position in cases:
        for price in (1.0, 20.0):
            eligible = _explosive_snap("BOUNDARY", change, rvol, position, price)
            assert [item.snapshot.symbol for item in profile([eligible], config)] == ["BOUNDARY"]
        for price in (0.99, 20.01):
            ineligible = _explosive_snap("OUTSIDE", change, rvol, position, price)
            assert profile([ineligible], config) == []


def test_exact_price_boundaries_are_eligible() -> None:
    config = BotConfig()
    one_dollar = _explosive_snap("ONE", change=5, rvol=5, range_position=0.5, price=1.0)
    twenty_dollars = _explosive_snap("TWENTY", change=5, rvol=5, range_position=0.5, price=20.0)

    assert [item.snapshot.symbol for item in screen_candidates([one_dollar, twenty_dollars], config)] == [
        "ONE", "TWENTY"
    ]


def test_momentum_chase_cap_rejects_extended_movers() -> None:
    # Coil-not-spike: +25% is already too late by default; the cap is tunable.
    extended = _explosive_snap("LATE", change=25, rvol=10, range_position=0.9)

    assert screen_candidates([extended], BotConfig()) == []
    assert len(screen_candidates([extended], BotConfig(momentum_max_change_percent=30.0))) == 1
