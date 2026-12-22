"""Decision-time scans, historical reconstruction and time separation."""
from datetime import timedelta
import json

import pytest
from test_main_research import BELL, prints, features
from god_help_tradebot import adaptive_history as history, market_context as market, signal_features


def snapshots(reverse=False, scale=1):
    return [dict(symbol="A"+str(i), price=(2 if i < 4 else 15)*scale, volume=2000,
                 change_percent=(1 if reverse else -1)*(i-3.5), day_low=1, day_high=50)
            for i in range(8)]


def sector_map(stamp):
    return {"A"+str(i): dict(sector="X" if i < 4 else "Y", available_at=stamp.isoformat()) for i in range(8)}


def test_context_correlation_breadth_leadership_and_rotation():
    tracker = market.Tracker()
    for index, scale in enumerate([1., 1.02, 1.01, 1.03, 1.1, 1.04]):
        at = BELL + timedelta(seconds=30*index)
        current = tracker.observe(snapshots(index == 5, scale), at, sectors=sector_map(BELL))
    assert set(current["rotation"]["sectors"]) == {"long", "short"}
    assert set(current["rotation"]["price_bands"]) == {"long", "short"}
    long = market.fields(current, "A7", "long", "main")
    short = market.fields(current, "A7", "short", "main")
    assert long["co_movement"] == pytest.approx(1)
    assert long["leadership"] == 1 and short["leadership"] == 0
    assert long["breadth"] + short["breadth"] == pytest.approx(1)
    assert long["sector_strength"] > .5 > short["sector_strength"]
    assert all(0 <= v <= 1 for v in long.values())
    assert market.fields(current, "A7", "long", "fallback")["opportunity"] > long["opportunity"]
    assert not tracker.observe(snapshots()*2, at)
    assert not tracker.observe(snapshots(), BELL+timedelta(days=1))["history"]


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_market_restore_ignores_later_and_unavailable_information(tmp_path, tier):
    day = BELL.date().isoformat()
    stamp = BELL + timedelta(minutes=45)
    ahead = stamp+timedelta(seconds=3)
    (tmp_path/"sectors.json").write_text(json.dumps(sector_map(ahead)))
    rows = [dict(snapshots=snapshots(changed), time=t.isoformat()) for t, changed in [(stamp, False),(ahead, True)]]
    (tmp_path/(day+".jsonl")).write_text("".join(json.dumps(r)+"\n" for r in rows))
    req = [("A7", "long", tier, stamp), ("A7", "long", tier, ahead)]
    first, second = market.restore(tmp_path, day, req)
    assert first["sector_strength"] is None and second["sector_strength"] > .5
    assert not first["leadership"] and first["breadth"] != second["breadth"]
    delayed = [("A7", "long", tier, ahead+timedelta(minutes=2))]
    assert not any(market.restore(tmp_path, day, delayed)[0].values())


def scan(tier, side, minute, **changes):
    row = dict(dict.fromkeys(signal_features.FIELDS), symbol="AAA", rank=1, score=1, tier=tier,
               day=BELL.date().isoformat(), time=(BELL+timedelta(minutes=minute)).isoformat(),
               outcome="target", side=side, remaining=1., strategy="breakout", regime="up")
    return {**row, **changes}


@pytest.mark.parametrize("tier,minute", [("main",-5),("fallback",15)])
@pytest.mark.parametrize("side", ["long", "short"])
def test_training_proxies_have_real_availability_and_no_retroactive_credit(tmp_path, tier, minute, side):
    now = BELL + timedelta(days=4)
    def measure(at, label="target"):
        rows = [scan(tier, side, minute, outcome=label)]
        if tier == "fallback":
            rows.append(scan(tier, side, 30))
        return history.replay(tmp_path, None, at, study=dict(status="measured", promotion_eligible=False,
                                                           _adaptive_scans=rows))
    assert measure(BELL)["rows"] == []
    assert not measure(now, "ambiguous_stop")["rows"]
    first = measure(now)
    assert first["status"] == "measured" and not first["promotion_eligible"]
    assert first["samples"] == 1 and first["rows"][0]["available_day"] == now.date().isoformat()
    assert measure(now+timedelta(days=1)) == first
    assert measure(now+timedelta(days=1), "stop")["rows"][0]["available_day"] > now.date().isoformat()
    assert measure(now-timedelta(days=1))["status"] == "invalid"


def test_opening_original_clock_and_roster_do_not_see_future_labels():
    cutoff = BELL - timedelta(minutes=5)
    pre = prints(count=65, bell=cutoff)
    readings = features(pre, cutoff, 9, 25, [1500]*10, .02)
    assert history.opening("AAA", "long", cutoff, pre, readings, .02, 10)["remaining"] is None
    pre[min(pre)] = (10, 10.2, 6, 10, 3000)
    readings = features(pre, cutoff, 9, 25, [1500]*10, .02)
    row = history.opening("AAA", "long", cutoff, pre, readings, .02, 10)
    assert row["remaining"] is not None and row["time"] == cutoff.isoformat()
    pre[cutoff.timestamp()] = (1,10,1,9,90000)
    assert not history.opening("AAA", "long", cutoff, pre, readings, .02, 10)
    rosters = history.Rosters()
    rosters.add([scan("main", "long", -5, symbol="A"+str(i), score=i,
                      outcome="stop" if i else "target") for i in range(5)])
    assert [r["symbol"] for r in rosters.records()] == ["A4","A3","A2"]


def test_timing_and_counterfactual_attribution_are_diagnostic():
    slate = [scan("fallback","short",15, symbol=s, rank=k, outcome="stop" if k != 3 else "target")
             for k,s in enumerate(["AA","BB","CC"],1)]
    trade = dict(opened_at=(BELL+timedelta(minutes=16)).isoformat(), tier="fallback", side="short",
                 symbol="AA", realized_pct=-.02)
    result = history.diagnostics(slate,trades=[trade])
    group = result["groups"]["fallback/short"]
    assert not result["promotion_eligible"] and group["attribution"]["alternative_hit"] == 1
    assert group["selection"]["other_target_on_miss"] == 1 and group["latest"]["similar_dates"] == 0
