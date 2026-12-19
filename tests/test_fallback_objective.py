"""Target-first ranking uses the same information at receipt on every path."""
from dataclasses import replace
from decimal import Decimal
import json

import pytest

from god_help_tradebot.fallback import FallbackEngine, shadow_slots
from god_help_tradebot.fallback_objective import priority
from god_help_tradebot.paper import Quote
from god_help_tradebot.schedule import get_trading_session
from god_help_tradebot.selection_signals import REACH_RULES
from test_fallback import CONFIG, DAY, at, snap


def rank(series, *, start=10, spacing=1, profile=0, extras=None):
    engine = FallbackEngine()
    for i in range(len(next(iter(series.values())))):
        minute = start + spacing * i
        rows = [snap(values[i], minute, name, **(extras or {}).get(name, {}))
                for name, values in series.items()]
        ranked = engine.rank(rows, at(minute), replace(CONFIG, selection_profile=profile))
    return ranked, engine.shadow


def test_close_breaks_target_ties_without_outvoting_a_higher_target_band():
    assert priority(.5, 1) < priority(.51, 0)
    assert priority(.5, .8) > priority(.5, .5)
    assert 0 <= priority(0, 0) < priority(1, 1) <= 1


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_directional_room_and_adverse_path_matter_even_at_same_end_price(side, sign):
    prices = {"SMOOTH": [0, .04, .10, .16, .22, .30],
              "SMALL": [.01, .02, .03, .04, .05, .06],
              "CHOP": [0, .27, -.08, .16, .22, .30]}
    rows = {symbol: [10 + sign * v for v in values] for symbol, values in prices.items()}
    picks, shadow = rank(rows)
    assert picks[0].symbol == "SMOOTH" and all(p.side == side for p in picks)
    assert picks == rank(dict(reversed(list(rows.items()))))[0]
    by_name = {p.symbol: p.evidence for p in picks}
    best = by_name["SMOOTH"]
    assert best["target_pct"] == .04 and best["stop_pct"] == .02
    assert best["target_room"] > by_name["SMALL"]["target_room"]
    assert best["resilience"] == 1 > by_name["CHOP"]["resilience"]
    assert best["target_score"] > by_name["CHOP"]["target_score"]
    assert best["close_score"] > by_name["SMALL"]["close_score"]
    assert best["coverage"] == 1 and best["signed_activity"] == sign
    assert best["before_depth"] == picks[0].score
    assert all(p in shadow for p in picks)
    json.dumps(by_name, allow_nan=False)


def test_joint_profiles_can_change_the_real_winner_with_the_same_tape():
    prices = {"FLOW": [10 + .17 * i / 5 for i in range(6)], "FOLLOW": [10 + .3 * i / 5 for i in range(6)]}
    extras = {"FLOW": dict(average_volume=35_000), "FOLLOW": dict(average_volume=350_000)}
    flow, _ = rank(prices, profile=1, extras=extras)
    continuation, _ = rank(prices, profile=2, extras=extras)
    assert (flow[0].symbol, continuation[0].symbol) == ("FLOW", "FOLLOW")
    assert (flow[0].evidence["selection_profile"], continuation[0].evidence["selection_profile"]) == (1, 2)
    assert flow[0].evidence["flow_support"] > continuation[0].evidence["flow_support"]
    assert continuation[0].evidence["directional_support"] > flow[0].evidence["directional_support"]


def test_completed_bars_use_only_known_prior_history_and_no_fabricated_quote():
    series = dict(ONE=[10.04, 10.12, 10.25])
    def select(cutoff):
        info = dict(live_quote_available=False, prior_session_range=12, reach_rules=REACH_RULES,
                    reach_asof=at(cutoff).isoformat())
        picks, _ = rank(series, start=5, spacing=5, extras=dict(ONE=info))
        return picks[0].evidence
    assert select(0)["prior_session_range"] == 12
    assert select(5)["prior_session_range"] is None
    assert select(0)["path_minutes"] == 10
    # An unavailable prior volume reference cannot qualify an early competition trade.
    assert not rank(series, start=5, spacing=5, extras=dict(ONE=dict(average_volume=0)))[0]
    assert rank(series, start=80, spacing=5, extras=dict(ONE=dict(average_volume=0)))[0]


@pytest.mark.parametrize("sign", (1, -1))
def test_historical_opening_range_is_only_usable_after_third_bar_receipt(sign):
    engine = FallbackEngine()
    for minute in (5, 10):
        engine.observe([snap(10 + sign * minute / 100, minute)], at(minute))
    assert not engine.completed_opening_range("ABC", at(15), 9.8, 10.2)
    first, = engine.rank([snap(10 + sign * .15, 15)], at(15), CONFIG)
    assert not first.evidence["opening_from_m5"]
    for low, high in [(9.99, 10.01), (0., 20.), (float("nan"), 10.2), (9.8, float("inf"))]:
        assert not engine.completed_opening_range("ABC", at(15), low, high)
    assert engine.completed_opening_range("ABC", at(15), 9.8, 10.2)
    assert not engine.completed_opening_range("ABC", at(15), 9.8, 10.3)
    assert not first.evidence["opening_from_m5"] and first.evidence["opening_high"] is None
    later, = engine.rank([snap(10 + sign * .25, 20)], at(20), CONFIG)
    assert later.strategy == "breakout"
    assert later.evidence["opening_from_m5"] and later.evidence["intervals"] == 3
    assert (later.evidence["opening_low"], later.evidence["opening_high"]) == (9.8, 10.2)
    assert not engine.completed_opening_range("ABC", at(20), 9.8, 10.2)
    assert not engine.completed_opening_range("ABC", at(15), 9.8, 10.2)


def test_first_three_on_each_side_use_distinct_actual_picks_not_duplicate_setups():
    series = {f"{direction}{n}": [10 + sign * v for v in (0, .04, .1, .16, .22, .3)]
              for n in range(4) for direction, sign in (("A", 1), ("B", -1))}
    picks, shadow = rank(series, start=85)
    assert len(picks) == 8
    assert all(p.strategy != "participation" for p in picks)
    assert any(p.strategy == "participation" for p in shadow)
    for label, side in (("joint_rank", None), ("side_rank", "long"), ("side_rank", "short")):
        numbered = sorted((p.evidence[label], p.symbol) for p in shadow
                          if label in p.evidence and (side is None or p.side == side))
        assert numbered == list(enumerate([p.symbol for p in picks if side is None or p.side == side][:3], 1))
    roster = [dict(strategy=p.strategy, side=p.side, score=p.score, symbol=p.symbol, evidence=p.evidence)
              for p in shadow]
    recorded = shadow_slots(roster, at(90), get_trading_session(DAY), {})
    assert len([r for r in recorded if r.get("ranks")]) == 6


def test_early_close_discounts_a_move_that_would_need_the_full_observation_window():
    # 12:59 ET closing exit. Hold size, spread and cumulative volumes fixed.
    def read(start):
        engine = FallbackEngine()
        for i in range(6):
            p = snap(10 + i * .05, i)
            picks = engine.rank([p], at(start + i), CONFIG)
        return picks[0].evidence
    earlier, late = read(100), read(203)
    assert earlier["target_room"] > late["target_room"]
    assert earlier["target_score"] > late["target_score"]
    assert earlier["close_score"] > late["close_score"]


def test_stale_mandatory_observation_loses_tape_credit_without_losing_participation():
    engine = FallbackEngine()
    for minute in range(88, 91):
        s = snap(10 + (minute - 88) / 10, minute)
        ranked = engine.rank([s], at(minute), CONFIG)
    assert ranked[0].evidence["coverage"] > 0
    sparse, = engine.rank([s], at(91), CONFIG)
    assert sparse.strategy == "participation"
    assert sparse.evidence["coverage"] == 0 and sparse.evidence["signed_activity"] is None
    assert sparse.evidence["target_score"] < ranked[0].evidence["target_score"]
    quote = Quote(s.symbol, Decimal(9), Decimal(11), Decimal(10), Decimal(500), Decimal(500), asof=at(91))
    wider = sparse.execution_score(quote)
    tighter = sparse.execution_score(replace(quote, bid=Decimal("10.19"), ask=Decimal("10.21")))
    assert 0 < wider < tighter


@pytest.mark.parametrize("sign,side", [(1, "short"), (-1, "long")])
def test_mandatory_conflict_uses_fresh_direction_only_when_allowed(sign, side):
    def reserve(config=CONFIG, allow_shorts=None, sparse=False):
        engine = FallbackEngine()
        for i, distance in enumerate((.9, .7, .5, .3)):
            if sparse and i < 3:
                continue
            # Below the competition volume floor, all four snapshots still
            # have increasing traded volume and a large prior move.
            current = snap(10 + sign * distance, 87 + i, volume=1_000 + i * 100)
            picks = engine.rank([current], at(87 + i), config, allow_shorts=allow_shorts)
        pick, = picks
        assert pick.strategy == "participation"
        return pick.side

    assert reserve() == side
    assert reserve(sparse=True) != side
    assert reserve(allow_shorts=False) == "long"
    assert reserve(replace(CONFIG, allow_shorts=False)) == "long"


@pytest.mark.parametrize("sign,side", [(1, "long"), (-1, "short")])
def test_mandatory_keeps_a_confirmed_trend(sign, side):
    engine = FallbackEngine()
    for i in range(4):
        stock = snap(10 + sign * i * .15, 87 + i, volume=10_000 + 100 * i)
        picks = engine.rank([stock], at(87 + i), CONFIG)
    assert len(picks) == 1 and picks[0].side == side and picks[0].strategy == "participation"
