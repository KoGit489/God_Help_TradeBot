"""Absolute target checks run even with one nomination and no fitted model."""
from dataclasses import replace
from datetime import timedelta, timezone
import json
from math import sqrt

import pytest

from god_help_tradebot import candidate_quality as quality, market_context, signal_features
from god_help_tradebot.fallback import FallbackPick
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.selection_signals import REACH_RULES, SELECTION_RULES
from test_fallback import BELL, at, snap


SIDES = [("long", 1), ("short", -1)]


def stock(sign):
    # Same price, symmetric favorable range. Neither open nor any fill
    # is needed before the bell.
    return snap(10, 0, previous_close=None, open_price=None, change_percent=50 * sign,
                day_low=5 if sign > 0 else 9, day_high=15 if sign < 0 else 11,
                prior_session_range=40, premarket_range=60,
                reach_rules=REACH_RULES, reach_asof=at(-5).isoformat())


def context(s, sign, when=BELL, first=.1, last=.3, gaps=(60, 60)):
    history = market_context.Tracker()
    for ago, offset in ((sum(gaps), first + last), (gaps[-1], last), (0, 0)):
        snapshot = replace(s, price=s.price - sign * offset)
        observed = history.observe([snapshot], when - timedelta(seconds=ago))
    return observed


@pytest.mark.parametrize("side,sign", SIDES)
def test_lone_main_directional_extension_beyond_measured_range(side, sign):
    s = stock(sign)
    before = BELL - timedelta(seconds=14)
    row = quality.main(s, side, before)
    assert row["status"] == "defer" and row["defer"]
    assert row["flow"] == "unknown" and row["acceleration"] is None
    assert row["target_price"] == pytest.approx(10 + 3 * sign)
    assert row["stop_price"] == pytest.approx(10 - sign)
    assert row["target_distance_pct"] == row["target_pct"] == row["shortfall_pct"] == 30
    assert row["stop_pct"] == 10 and row["directional_change_pct"] == 50
    assert row["range_pct"] == 40 and row["used_pct"] == 50 and row["required_range_pct"] == 80
    assert row["remaining"] == row["remaining_pct"] == signal_features.main(s, side)["remaining"] == 0
    assert row["multiplier"] == pytest.approx(.90)
    assert {"range_consumed", "extended_from_both_anchors"} <= set(row["reasons"])
    assert quality.main(s, side, before.astimezone(timezone.utc)) == row
    assert quality.main(replace(s, symbol="XYZ"), side, before) == row
    assert json.loads(json.dumps(row, allow_nan=False)) == row


@pytest.mark.parametrize("side,sign", SIDES)
def test_no_single_zero_remaining_veto_no_activity_or_second_anchor(side, sign):
    s = stock(sign)
    flat = replace(s, change_percent=2 * sign)
    contrary = replace(s, previous_close=10 + sign)
    thin = replace(s, same_time_relative_volume=0, selection_rules=SELECTION_RULES,
                   selection_asof=BELL.isoformat(), selection_history_days=3,
                   prior_session_range=90, premarket_range=80)
    for scan in (flat, contrary, thin):
        row = quality.main(scan, side, BELL)
        assert row["remaining"] == 0
        assert row["status"] == "pass" and not row["defer"]
    prior = replace(s, previous_close=10 - sign * 5)
    assert quality.main(prior, side, BELL)["defer"]
    # At least one whole target of movement must already have been used.
    small = replace(s, day_low=7.5, day_high=12.5, prior_session_range=25)
    assert not quality.main(small, side, BELL)["defer"]


@pytest.mark.parametrize("side,sign", SIDES)
def test_main_room_uses_original_matched_clock_and_ignores_future_signals(side, sign):
    s = replace(stock(sign), day_low=9., day_high=11., premarket_range=50.,
                prior_session_range=80., same_time_relative_volume=.25,
                selection_asof=BELL.isoformat(), selection_history_days=3, selection_rules=SELECTION_RULES)
    row = quality.main(s, side, BELL)
    assert row["status"] == "pass" and row["range_pct"] == 50
    assert row["remaining"] == signal_features.main(s, side)["remaining"]
    assert row["remaining_pct"] == pytest.approx(20.)
    assert row["shortfall_pct"] == pytest.approx(10.)
    assert row["multiplier"] == pytest.approx(1. - .10 / 3)
    for invalid in (at(5), at(-5)):
        stale = quality.main(replace(s, selection_asof=invalid.isoformat()), side, BELL)
        assert stale["remaining_pct"] == pytest.approx(40)
        assert stale["multiplier"] == 1 and not stale["defer"]


@pytest.mark.parametrize("side,sign", SIDES)
@pytest.mark.parametrize("first,last,gaps,flow", [
    (.1, .3, (60, 60), "accelerating"),
    (.1, .3, (10, 60), "slowing"),  # larger move, slower pace
    (.3, .1, (60, 10), "accelerating"),
    (.3, .1, (60, 60), "slowing"),
    (.2, .2, (60, 60), "steady"),
    (.2, .01, (60, 60), "stalling"),
    (.2, -.2, (60, 60), "reversing"),
    (-.2, .3, (60, 60), "steady"),  # rebound without two favorable intervals
])
def test_acceleration_needs_two_consecutive_moves_and_true_clock(side, sign, first, last, gaps, flow):
    s = stock(sign)
    tape = context(s, sign, BELL, first, last, gaps)
    row = quality.main(s, side, BELL, tape)
    assert row["flow"] == flow
    assert row["acceleration"] == pytest.approx(600 * (last / gaps[1] - first / gaps[0]))
    assert row["defer"] == (flow != "accelerating")
    assert row["multiplier"] == (1. if flow == "accelerating" else .9)


@pytest.mark.parametrize("invalid", [
    {"synthetic": True}, {"inferred": True}, {"partial": True}, {"complete": False},
    {"delay_minutes": 15}, {"delayed": True}, {"available_at": at(5).isoformat()},
    {"time": BELL.isoformat()}, {"time": at(-3).isoformat()}, {"time": at(1).isoformat()},
    {"time": at(-1).replace(tzinfo=None).isoformat()}, {"prices": {"ABC": True}},
    {"prices": {"ABC": float("nan")}}, {"prices": {"ABC": 0}}, {"prices": {}},
])
def test_invalid_or_lookahead_scan_cannot_override_extension(invalid):
    s = stock(1)
    tape = context(s, 1)
    tape["history"][-1].update(invalid)
    row = quality.main(s, "long", BELL, tape)
    assert row["defer"] and row["flow"] == "unknown" and row["acceleration"] is None


def test_context_must_be_the_same_decision_scan_and_no_gaps():
    s = stock(1)
    tape = context(s, 1)
    for invalid in (dict(tape, time=at(-1).isoformat()), dict(tape, prices={"ABC": 11}),
                    dict(tape, history=tape["history"][:1]), context(s, 1, gaps=(121, 60))):
        assert quality.main(s, "long", BELL, invalid) == quality.main(s, "long", BELL)


@pytest.mark.parametrize("side,sign", SIDES)
@pytest.mark.parametrize("poll", [10, 30])
def test_cached_polls_preserve_discovery_velocity_and_old_adaptive_inputs(side, sign, poll):
    s = stock(sign)
    live, replay = market_context.Tracker(), market_context.Tracker()
    seen = []
    for elapsed in range(0, 181, poll):
        stamp = BELL + timedelta(seconds=elapsed - 120)
        scan = replace(s, price=s.price - sign * (.4 if elapsed < 60 else .3 if elapsed < 120 else 0))
        current = live.observe([scan], stamp)
        restored = replay.observe([SessionRecorder._snapshot_to_dict(scan)], stamp)
        assert restored == current
        # The original breadth, leadership and correlation windows still
        # see every poll. No historical record is rewritten on a cache hit.
        old = market_context.build([scan], stamp, previous=seen)
        seen.append(old)
        assert {k: v for k, v in current.items() if k != "discovery"} == old
        assert market_context.fields(current, "ABC", side, "main") == market_context.fields(old, "ABC", side, "main")
        result = quality.main(scan, side, stamp, json.loads(json.dumps(current)))
        if elapsed < 120:
            assert result["flow"] == "unknown"
        elif elapsed < 180:
            assert result["flow"] == "accelerating" and not result["defer"]
            assert result["acceleration"] == pytest.approx(2.)
            assert current["discovery"]["time"] == BELL.isoformat()
        else:
            assert result["flow"] == "stalling" and result["defer"]


def test_missing_cache_reference_future_or_expired_refresh_cannot_rescue():
    s = stock(1)
    history = market_context.Tracker()
    for ago, mark in ((120, 9.6), (60, 9.7), (30, 9.7), (0, 10)):
        current = history.observe([replace(s, price=mark)], BELL - timedelta(seconds=ago))
    assert quality.main(s, "long", BELL, current)["flow"] == "accelerating"
    for bad in (dict(current, history=[]), dict(current, discovery=None),
                dict(current, discovery=dict(current["discovery"], time=at(1).isoformat())),
                dict(current, time=at(1).isoformat())):
        row = quality.main(s, "long", market_context.source_time(bad["time"]), bad)
        assert row["flow"] == "unknown" and row["defer"]


def test_discovery_does_not_break_nomination_journal_budget():
    tracker = market_context.Tracker()
    names = [f"NAME{i:016d}" for i in range(market_context.MAX_SCAN)]
    for elapsed in range(0, 181, 10):
        stamp = BELL + timedelta(seconds=elapsed)
        price = 9.123456789012345 + (elapsed // 60) / 10
        roster = [dict(symbol=s, price=price, day_high=12., day_low=5.,
                       change_percent=37.123456789012345, volume=100000) for s in names]
        ctx = tracker.observe(roster, stamp)
    assert len(ctx["history"]) == market_context.HISTORY
    assert len(ctx["prices"]) == market_context.MAX_SCAN
    assert len(json.dumps(ctx, separators=(",", ":"))) < 512 * 1024


@pytest.mark.parametrize("bad", [
    {"price": False}, {"price": float("inf")}, {"day_low": float("nan")}, {"day_high": 9},
    {"prior_session_range": True}, {"premarket_range": 29}, {"reach_rules": None},
    {"reach_asof": at(5).isoformat()}, {"reach_asof": at(-1440).isoformat()},
])
def test_invalid_main_range_or_clock_is_unknown_neutral(bad):
    s = replace(stock(1), **bad)
    row = quality.main(s, "long", BELL)
    assert row["status"] == "unknown" and not row["defer"] and row["remaining"] is None
    assert row["multiplier"] == 1
    json.dumps(row, allow_nan=False)


@pytest.mark.parametrize("side,sign", SIDES)
def test_fallback_mirrors_live_replay_early_close_and_ignores_labels_or_score(side, sign):
    when = at(15)
    s = replace(stock(sign), day_low=9., day_high=11.)
    e = dict(active=True, prior_session_range=15, from_open=sign * .1,
             matched_volume=.25, selection_rules=SELECTION_RULES,
             selection_asof=when.isoformat(), selection_history_days=3)
    pick = FallbackPick(s, side, "continuation", -25, e)
    raw = dict(symbol=s.symbol, side=side, evidence=e, signal_price=s.price,
               signal_low=s.day_low, signal_high=s.day_high, signal_volume=s.volume)
    row = quality.fallback(pick, when)
    assert row == quality.fallback_raw(dict(raw, rank=1, entry_price=20, outcome="target"), when)
    assert row == quality.fallback(replace(pick, score=float("inf")), when)
    assert row["remaining"] == signal_features.fallback_raw(raw, when)["remaining"]
    assert row["remaining_pct"] == pytest.approx(5 * sqrt((209 - 15) / 209) * .5)
    assert row["target_pct"] == 4 and row["stop_pct"] == 2
    assert row["target_price"] == pytest.approx(10 + sign * .4)
    assert row["stop_price"] == pytest.approx(10 - sign * .2)
    assert row["status"] == "pass" and .9 < row["multiplier"] < 1.
    confirmed = quality.fallback(pick, when, context(s, sign, when))
    assert confirmed["flow"] == "accelerating" and confirmed["multiplier"] == 1.
    assert quality.fallback(pick, at(209))["status"] == "unknown"


@pytest.mark.parametrize("side,sign", SIDES)
def test_fallback_full_exhaustion_or_absence_never_veto_participation(side, sign):
    pick = FallbackPick(stock(sign), side, "participation", 0,
                        dict(prior_session_range=10, from_open=.5 * sign))
    row = quality.fallback(pick, at(180))
    assert row["remaining"] == 0 and row["multiplier"] == .9
    assert row["status"] == "pass" and not row["defer"]
    blank = quality.fallback(replace(pick, evidence={}), at(180))
    assert blank["status"] == "unknown" and blank["remaining"] is None
    assert blank["target_distance_pct"] == 4 and not blank["defer"] and blank["multiplier"] == 1.
    for when in (None, BELL.replace(tzinfo=None), at(-1), at(210), at(1440)):
        assert quality.fallback(pick, when)["status"] == "unknown"
