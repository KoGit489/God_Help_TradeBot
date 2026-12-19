"""Adversarial checks of precommitted research. All observations here are synthetic fixtures."""
from __future__ import annotations

from datetime import date, datetime, timedelta
from itertools import chain

import pytest

from god_help_tradebot import finalists as study
from god_help_tradebot.finalist_models import ARMS, activity_discount, fit, forecast
from god_help_tradebot.finalist_comparison import FAMILY, compare, predict
from god_help_tradebot.locked_validation import _load, _period
from god_help_tradebot.schedule import EASTERN, get_trading_session


START = date(2025, 5, 30)
NOW = datetime(2025, 5, 30, 17, tzinfo=EASTERN)
FIRST = _period(START)
SECOND = _period(date.fromisoformat(FIRST[-1]))
THIRD = _period(date.fromisoformat(SECOND[-1]))


def at(key):
    return get_trading_session(date.fromisoformat(key)).market_close + timedelta(minutes=20)


def pick(day, rank=1, group="long", outcome="stop", **kwargs):
    values = dict(day=day, symbol="ABC" + str(rank) + day.replace("-", ""), rank=rank, group=group,
                  time=datetime.fromisoformat(day + "T10:00:00").replace(tzinfo=EASTERN).isoformat(),
                  side="short" if group in ("short", "bearish") else "long",
                  remaining=.9 if rank == 2 else .1, safety=.8 if rank == 2 else .1,
                  retention=.9 if rank == 2 else .2, persistence=.95 if rank == 2 else .1,
                  outcome=outcome, net_return={"target": .039, "stop": -.022, "neither": .017,
                                               "unmeasured": None}[outcome])
    return {**values, **kwargs}


def slate(day, group="long"):
    return [pick(day, 1, group, gave_back=True), pick(day, 2, group, "target"),
            pick(day, 3, group, "neither", gave_back=False)]


def rows(dates, group="long"):
    return list(chain.from_iterable(slate(day, group) for day in dates))


def test_prior_days_only_distinct_tickers_and_side_models():
    base = rows(FIRST)
    assert not forecast(base[1], fit(base[:-3], "fallback"))
    for extra in ("joint", "post_long", "short"):
        model = fit(base[:-3] + rows(FIRST, extra), "fallback")
        assert model["long"]["days"] == 19
        assert not forecast(base[1], model)
    concentrated = [dict(r, symbol="ABC" if r["rank"] == 1 else r["symbol"]) for r in base]
    assert not forecast(base[1], fit(concentrated, "fallback"))
    base[0] = pick(FIRST[0], outcome="unmeasured")
    assert fit(base, "main")["long"]["days"] == 19


def test_forecasts_target_and_stop_compete_and_misses_keep_stops():
    base = rows(FIRST)
    model = fit(base, "fallback")
    best = forecast(base[1], model)
    assert 1 > best["target"] > best["stop"] > 0
    weak = forecast(base[0], model)
    assert weak["target"] < best["target"]
    assert weak["positive_close"] == pytest.approx(.5)
    assert weak["target_fraction"] == pytest.approx(.5 * .017 / .04)
    assert weak["close_return"] == pytest.approx(.017)
    assert weak["giveback"] == pytest.approx(.5)
    assert "positive_close" not in best  # No miss in that band
    assert not forecast(pick(SECOND[0], group="short"), model)
    assert forecast(base[0], fit(base, "main"))["target_fraction"] == pytest.approx(.5 * .017 / .30)
    bars = forecast(base[0], fit(base, "main", bars=True))
    assert "giveback" not in bars and "expected_net" not in bars


def test_all_seven_arms_rank_without_labels_and_abstain_without_inputs():
    prior = rows(FIRST)
    for day in FIRST[:6]:
        prior[3*FIRST.index(day)+1] = pick(day, 2, "long", "neither")
    model = fit(prior, "fallback")
    test = slate(SECOND[0])
    result = predict(test, model)["long"]
    assert set(result["picks"]) == set(ARMS)
    assert result["picks"]["A"] == 1
    assert all(result["picks"][k] == 2 for k in "BCDEFG")
    assert result["duels"] == [[1, 2, 2], [1, 3, 1], [2, 3, 2]]
    unseen = [dict(r, outcome="unmeasured", net_return=None, gave_back=None) for r in test]
    assert predict(unseen, model) == predict(test, model)
    assert not predict(test[:2], model)
    test[0]["safety"] = None
    assert set(predict(test, model)["long"]["picks"]) == set("ABE")


def test_partial_paths_never_improve_pair_rate_or_allow_substitution():
    group = slate(FIRST[0])
    group[2] = pick(FIRST[0], 3, outcome="unmeasured")
    result = compare([dict(rows=group, predictions=predict(group, fit([], "main")))], "main", "long")
    assert result["unmeasured"] == 1 and result["any_target"] == 0
    assert result["arms"]["B"]["predicted"] == 1 and result["arms"]["B"]["paired"] == 0
    assert result["arms"]["D"]["abstained"] == 1


@pytest.mark.parametrize("change", [
    dict(symbol="../path"), dict(rank=True), dict(rank=3), dict(remaining=float("nan")),
    dict(safety=-1), dict(retention=True), dict(net_return=float("inf")), dict(side="short"),
    dict(time=FIRST[1] + "T10:00:00-04:00"), dict(time=FIRST[0] + "T15:00:00"),
    dict(gave_back=False), dict(group="post_long"), dict(outcome="win"),
])
def test_invalid_observations_fail_closed(tmp_path, change):
    report = study.audit(tmp_path, NOW, {}, {"main": [{**pick(FIRST[0]), **change}]}, {})
    assert report["status"] == "invalid" and not report["promotion_eligible"]


def test_duplicate_mixed_or_skipped_ranks_never_become_a_slate():
    a, b, c = slate(FIRST[0])
    for invalid in ([a, b, a], [a, c], [a, dict(b, symbol=a["symbol"])],
                    [a, dict(b, time=b["time"].replace("10:", "11:"))]):
        with pytest.raises(ValueError):
            study._collect("main", invalid)


def test_fixed_windows_use_only_preceding_periods_and_never_rewrite_evidence(tmp_path):
    initial = study.audit(tmp_path, NOW, {}, {}, {})
    assert initial["forward"]["main"]["blocks"][0]["first"] == FIRST[0]
    locked = next((tmp_path / "shadow" / "finalists").iterdir())
    base = rows(FIRST + SECOND + THIRD[:1])
    observed = {"fallback": base}
    result = study.audit(tmp_path, at(THIRD[0]), {}, observed, {})
    assert not result["promotion_eligible"] and result["status"] == "collecting"
    first, second, third = result["forward"]["fallback"]["blocks"]
    assert first["earlier_evidence"]["long"]["days"] == 0
    assert second["earlier_evidence"]["long"]["days"] == 20
    assert third["earlier_evidence"]["long"]["days"] == 40
    assert "groups" not in third
    assert not first["groups"]["long"]["arms"]["D"]["predicted"]
    assert second["groups"]["long"]["arms"]["D"]["predicted"] == 20
    assert second["groups"]["long"]["forecast_checks"]["target"]["days"] == 20
    assert result["forward"]["main"]["blocks"][2]["earlier_evidence"]["long"]["days"] == 0
    assert first["groups"]["long"]["arms"]["B"]["adjusted_tail"] == pytest.approx(FAMILY * 2 / 2**20)
    assert second["groups"]["long"]["arms"]["B"]["adjusted_tail"] == pytest.approx(FAMILY * 6 / 2**20)
    assert not first["repeated_for_review"] and "long/B" in second["repeated_for_review"]
    path = locked / "fallback" / (SECOND[0] + ".json")
    assert _load(path)["predictions"]["long"]["picks"]["D"] == 2
    before = path.read_bytes()
    base[60] = pick(SECOND[0], 1, outcome="target")
    changed = study.audit(tmp_path, at(THIRD[0]), {}, observed, {})
    assert changed["status"] == "source_changed"
    assert changed["forward"]["fallback"]["changed_sessions"] == [SECOND[0]]
    assert not changed["forward"]["fallback"]["blocks"][1]["repeated_for_review"]
    assert path.read_bytes() == before
    path.write_text("{}")
    assert study.audit(tmp_path, at(THIRD[0]), {}, observed, {})["status"] == "invalid"


def test_early_close_deadline_impaired_missing_and_pending(tmp_path):
    start = datetime(2025, 11, 26, 20, tzinfo=EASTERN)
    day = "2025-11-28"
    data = {"main": slate(day), "fallback": slate(day, "post_long")}
    study.audit(tmp_path, start, {}, {}, {})
    assert at(day).hour == 13
    before = study.audit(tmp_path, at(day) - timedelta(seconds=1), {}, data, {})
    assert before["forward"]["main"]["blocks"][0]["sealed"] == 0
    waiting = study.audit(tmp_path, at(day), {}, data, {"main": {day}}, {"fallback"})
    assert waiting["forward"]["fallback"]["status"] == "waiting_for_inputs"
    block = waiting["forward"]["main"]["blocks"][0]
    assert block["impaired"] == 1 and block["observations"] == 0
    done = study.audit(tmp_path, at(block["last"]), {}, data, {"main": {day}})
    fallback = done["forward"]["fallback"]["blocks"]
    assert fallback[0]["after_entry_only"]["post_long"]["complete"] == 1
    assert fallback[0]["groups"]["long"]["complete"] == 0
    assert fallback[1]["earlier_evidence"]["long"]["days"] == 0
    assert done["forward"]["main"]["blocks"][0]["sealed"] == 20


def test_historical_warmup_counts_dates_without_rosters_and_cannot_seed_forward(tmp_path):
    history = [dict(r, net_return=r["net_return"] if r["outcome"] == "neither" else None, gave_back=None)
               for r in rows(FIRST + SECOND[:2])]
    result = study.audit(tmp_path, at(SECOND[1]), {"fallback": history}, {}, {})
    summary = result["historical"]["fallback"]["groups"]["long"]
    assert summary["complete"] == summary["any_target"] == 2
    assert summary["arms"]["D"]["targets"] == 2
    assert result["forward"]["fallback"]["blocks"][0]["earlier_evidence"]["long"]["days"] == 0
    partial = study._history("fallback", history[3:], at(SECOND[1]), FIRST + SECOND)
    assert partial["days"] == 2
    assert partial["groups"]["long"]["arms"]["D"]["abstained"] == 2


def test_volume_discount_does_not_extrapolate_or_impute_spikes():
    assert activity_discount(.25) == .5 and activity_discount(0) == 0
    assert all(activity_discount(v) == 1. for v in (None, True, float("nan"), -1, 1, 10))


def test_definition_change_starts_new_prospective_series_and_preserves_original(tmp_path, monkeypatch):
    first = study.audit(tmp_path, NOW, {}, {}, {})
    monkeypatch.setattr(study, "_methods", lambda: "new-methods")
    second = study.audit(tmp_path, at(FIRST[-1]), {}, {"main": rows(FIRST)}, {})
    assert first["plan_digest"] != second["plan_digest"]
    assert second["forward"]["main"]["blocks"][0]["first"] == SECOND[0]
    assert len(list((tmp_path / "shadow" / "finalists").glob("*/plan.json"))) == 2
