"""Synthetic chronological panels for the adaptive challenger. No market claims."""
from copy import deepcopy
from datetime import date, timedelta
import json
import random

import pytest

from god_help_tradebot import adaptive_model as model


def samples(days=40, tier="main"):
    results = []
    for i in range(days):
        day = (date(2025, 1, 6) + timedelta(days=i + 2 * (i // 5))).isoformat()
        for side in model.SIDES:
            for j, label in enumerate(("stop", "neither", "target")):
                results.append(dict(dict.fromkeys(model.FIELDS), side=side, day=day,
                                    symbol=f"{side[0].upper()}{(i + 4 * j) % 10:02d}",
                                    remaining=j / 2, regime=("up", "neutral", "down")[i % 3],
                                    outcome=label, net_return=(-.02, .015, model.TARGET[tier])[j]))
    return results


@pytest.mark.parametrize("tier", model.TARGET)
@pytest.mark.parametrize("days,known,admit", [(19, True, False), (20, True, True), (20, False, False),
                                              (39, False, False), (40, False, True)])
def test_strong_signal_requires_coverage_and_new_evidence(tier, days, known, admit):
    rows = samples(days, tier)
    if not known:
        for r in rows:
            r["regime"] = "unknown"
    report = model.diagnostics(rows, tier)
    assert not report["promotion_eligible"]
    for side in report["sides"].values():
        assert side["days"] == days and side["held_days"] == days - 10
        assert side["passed"] is admit
        assert side["sequential"]["threshold"] == 80
    table = model.fit(rows, tier)
    assert bool(table) is admit
    if table:
        assert model.valid(json.loads(json.dumps(table)), tier)
        for side in model.SIDES:
            slate = [(side, r) for r in rows[:6] if r["side"] == side]
            assert model.choose(table, slate) == 2
            assert model.choose(table, slate[:2]) is None
            assert model.explain(table, side, slate[0][1])
        bad = deepcopy(table)
        bad["sides"]["short"]["terms"]["remaining"][2] = float("nan")
        assert not model.valid(bad, tier)


@pytest.mark.parametrize("tier", model.TARGET)
@pytest.mark.parametrize("defect", ["missing_side", "duplicate", "delayed", "reverse", "proxy",
                                    "random", "no_hits", "single_name", "late"])
def test_bad_evidence_abstains(tier, defect):
    rows = samples(40, tier)
    rng = random.Random(501)
    for row in rows:
        if row["side"] != "short":
            continue
        if defect == "reverse" and row["day"] >= rows[-60]["day"]:
            row["remaining"] = 1 - row["remaining"]
        elif defect == "random":
            row["remaining"] = rng.random()
        elif defect == "no_hits":
            row["outcome"] = "stop"
        elif defect == "delayed":
            row["delayed"] = True
        elif defect == "proxy":
            row["source"] = "historical_bars"
        elif defect == "late":
            row["available_day"] = "2031-01-01"
        elif defect == "single_name":
            row["symbol"] = "ONE"
    if defect == "duplicate":
        rows += deepcopy(rows)
    if defect == "missing_side":
        rows = [r for r in rows if r["side"] == "long"]
    assert model.fit(rows, tier) is None


@pytest.mark.parametrize("tier", model.TARGET)
def test_auxiliary_data_cannot_add_dates_or_change_past(tier):
    rows = samples(20, tier)
    extra = [dict(r, promotion_eligible=False, auxiliary=True, available_day="2028-01-01") for r in samples(60)]
    assert not model.fit([], tier, auxiliary=extra)
    assert not model.fit(extra, tier)
    assert model.diagnostics(rows, tier) == model.diagnostics(list(reversed(rows)), tier, auxiliary=extra)
    assert model._effective([1]*8+[-1]*8) < 10
    assert not model._test([0]*300)["passed"]
    assert model._test([1]*10)["passed"]
