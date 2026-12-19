from copy import deepcopy
from datetime import timedelta

import pytest

from god_help_tradebot import fallback_history as history, locked_validation
from god_help_tradebot.config import BotConfig, regular_session_strategy
from test_parallel_sim import BELL, CLOSE

CONFIG = regular_session_strategy(BotConfig())
END = CLOSE - history.INTERVAL


def path_at(bell, direction, volume=30000):
    rows = {}
    for i in range(41):
        price = 10 + direction * min(3, i + 1) * .04
        opening = 10 if not i else price - direction * .01
        rows[(bell + i*history.INTERVAL).timestamp()] = (
            opening, max(price, opening)+.01, min(price, opening)-.01, price, volume + 10 * i)
    return rows


class Archive:
    def _load(self, symbol):
        return [], []


@pytest.mark.parametrize("sign,side", [(1, "long"), (-1, "short")])
def test_m5_history_freezes_the_ranking_and_requires_observed_prior_volume(sign, side):
    def replay(moved, known=True, missing=None, warm=3):
        stock = history.StockHistory()
        for i in reversed(range(warm+1)):
            bell = BELL - timedelta(days=i+int(i > 0))
            path = path_at(bell, sign, 10000 if i else 30000)
            stamp = (bell + timedelta(minutes=15)).timestamp()
            if not i and moved:
                path[stamp] = (10, 11 if sign == 1 else 10, 9 if sign < 0 else 10, 10, 99_999)
            if not i and missing is not None:
                del path[(bell + timedelta(minutes=missing)).timestamp()]
            stock.add(Archive(), "ABC", path, bell, bell + (END-BELL), known and i == 0,
                      (10, 10, 10, 10, 10), 12, {}, CONFIG)
        return stock

    a, b = replay(True), replay(False)
    assert a.days == [BELL.date().isoformat()]
    first = a.records[0]
    assert first["minutes"] == 15 and first["side"] == side and first["outcome"] == "target"
    assert first["score"] == b.records[0]["score"] and b.records[0]["outcome"] == "neither"
    assert not replay(True, False).records
    assert not replay(True, missing=5).records
    assert not any(r["minutes"] == 15 for r in replay(True, warm=2).records)
    assert replay(False, missing=30).records[0]["outcome"] == "unmeasured"


@pytest.mark.parametrize("side", ["long", "short"])
def test_ambiguous_bar_is_a_stop_and_final_candle_cannot_be_used(side):
    decision = BELL + timedelta(minutes=15)
    stamp = decision.timestamp()
    path = {stamp: (10, 11, 9, 10, 50000)}
    assert history._label(path, decision, END, side, CONFIG) == ("ambiguous_stop", None)
    assert history._label({}, decision, END, side, CONFIG) == ("unmeasured", None)
    path[stamp] = (10, 10, 10, 10, 1)
    path[stamp+300] = (10, 11, 9, 10, 123)
    assert history._label(path, decision, decision + history.INTERVAL, side, CONFIG) == ("neither", 0.0)


def test_first_roster_frozen_across_fixed_clocks_and_separate_plan(tmp_path):
    day = BELL.date().isoformat()
    first = dict(day=day, symbol="AAA", side="long", score=.8, volume=1000, minutes=15, strategy="breakout",
                 outcome="unmeasured", ambiguous_stop=False, last_mark=None)
    second = dict(first, symbol="BBB", side="short", score=.7, volume=9999, outcome="target")
    late = dict(first, symbol="CCC", score=.95, minutes=30, outcome="target")
    report = history.compare([late, second, first], [day], None, warmup=0)
    leaders = report["first_signal"]
    assert leaders["expanded"]["joint"]["target_rate"] is None
    assert leaders["competition"]["joint"]["target_rate"] == leaders["expanded"]["short"]["target_rate"] == 1
    assert report["by_minutes_after_open"]["30"]["joint"]["targets"] == 1
    assert not report["promotion_eligible"]
    now = CLOSE + timedelta(hours=1)
    regular = locked_validation.audit(tmp_path, deepcopy(report), now, [])
    locked = locked_validation.audit(tmp_path, report, now, [], tier="fallback")
    assert locked["status"] == "collecting" and regular["plan_digest"] != locked["plan_digest"]
    assert locked["policy"]["endpoint"] == "4_before_minus_2"
    assert len(list(tmp_path.rglob("plan.json"))) == 2
