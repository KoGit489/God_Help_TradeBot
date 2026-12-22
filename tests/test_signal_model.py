"""Synthetic outcomes verify safeguards, not profitability."""
from copy import deepcopy
from datetime import date, timedelta
import json
import random

import pytest

from god_help_tradebot import signal_model as sm


def samples(days=60, tier="main"):
    rows = []
    for i in range(days):
        day = (date(2025, 1, 6) + timedelta(days=i + 2 * (i // 5))).isoformat()
        for side in sm.SIDES:
            for j in range(3):
                # Long and short learn opposite coefficients. Rotate names
                # across ranks and repeat each pattern under all three regimes.
                signal = (0., .5, 1.)[j]
                outcome = ("stop", "neither", "target")[j]
                rows.append(dict(dict.fromkeys(sm.FIELDS, None), side=side, day=day,
                                 symbol=f"{side[0].upper()}{(i + 4 * j) % 10:02d}",
                                 remaining=signal if side == "long" else 1 - signal,
                                 regime=("up", "down", "neutral")[i % 3], outcome=outcome,
                                 net_return=(-.02, .5 * sm.TARGET[tier], sm.TARGET[tier])[j]))
    return rows


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_directional_explanations_and_canonical_round_trip(tier):
    rows = samples(tier=tier)
    table = sm.fit(rows, tier)
    assert sm.valid(table, tier)
    text = json.dumps(table, sort_keys=True, allow_nan=False, separators=(",", ":"))
    assert len(text) < 24000
    assert json.loads(text) == table == sm.fit(reversed(rows), tier)
    assert sm.valid(json.loads(text), tier)
    assert not sm.valid(table, "main" if tier == "fallback" else "fallback")
    for side, sign in (("long", 1), ("short", -1)):
        data = table["sides"][side]
        assert data["days"] == 60 and data["symbols"] == 10
        assert set(data["regimes"]) == {"up", "down", "neutral"}
        assert sign * data["pool"]["target"][1] > 0
        assert 0 < sign * data["regimes"]["up"]["target"][1] < sign * data["pool"]["target"][1]
        fields = dict(remaining=1, regime="up")
        result = sm.explain(table, side, fields)
        assert result["regime"] == "up"
        assert result["score"] == pytest.approx(result["baseline"] + sum(result["contributions"].values()))
        assert sign * result["contributions"]["remaining"] > 0
        assert result["contributions"]["failed_breakout"] == 0
        assert sm.explain(table, side, dict(fields, regime="unknown"))["regime"] == "pooled"
        assert sm.explain(table, side, dict(fields, net_return=100, outcome="stop", rank=3)) == result
        slate = [(side, dict(remaining=r, regime="up")) for r in (0., .5, 1.)]
        assert sm.choose(table, slate) == (2 if sign > 0 else 0)
        assert sm.choose(table, [slate[0]] * 3) == 0


def test_readiness_excludes_small_missing_or_single_sided_samples():
    assert sm.fit(samples(39), "main") is None
    assert sm.fit(samples(40), "main") is not None
    assert sm.fit([r for r in samples() if r["side"] == "long"], "main") is None
    assert sm.fit(samples(), "other") is None
    assert sm.fit([], "main") is None
    assert sm.fit([{}], "main") is None
    for key, bad in (("outcome", "unmeasured"), ("net_return", float("nan")),
                     ("net_return", None), ("remaining", True), ("regime", "garbage"),
                     ("symbol", "../abc"), ("symbol", "L04")):
        rows = samples(40)
        rows[0][key] = bad
        assert sm.fit(rows, "main") is None
        diag = sm.diagnostics(rows, "main")
        assert diag["sides"]["long"]["days"] == 39
        assert diag["sides"]["short"]["days"] == 40


def test_day_weight_and_ticker_diversity():
    rows = samples()
    # Each day may have one, two, or three eligible names.
    irregular = [r for i, r in enumerate(rows) if i % 12 not in (0, 1, 4)]
    m = sm.fit(irregular, "main")
    assert m["sides"]["long"]["pool"]["mean"][0] == .75
    assert m["sides"]["short"]["pool"]["mean"][0] == .5
    for r in rows:
        if r["outcome"] == "target" or r["remaining"] == .5:
            r["symbol"] = "ONE" if r["outcome"] == "target" else "TWO"
    assert sm.fit(rows, "main") is None


def test_single_loss_and_repeated_ticker_cannot_set_signal_weights():
    rows = samples()
    for r in rows:
        r["failed_breakout"] = 0.
        r["exhaustion"] = float(r["symbol"] in ("L00", "S00"))
    rows[0]["failed_breakout"] = 1.
    rows[3]["failed_breakout"] = 1.
    table = sm.fit(rows, "main")
    for key in ("failed_breakout", "exhaustion"):
        idx = sm.FIELDS.index(key)
        for side in sm.SIDES:
            model = table["sides"][side]
            for layer in (model["pool"], *model["regimes"].values()):
                assert layer["mean"][idx] is None
                assert layer["target"][idx + 1] == layer["close"][idx + 1] == 0


def test_regime_coverage_unknown_and_sparse_context_back_off():
    rows = samples()
    for r in rows:
        r["regime"] = "unknown"
    rows[-1]["regime"] = "down"
    table = sm.fit(rows, "fallback")
    assert not table["sides"]["short"]["regimes"]
    assert sm.explain(table, "short", rows[-1])["regime"] == "pooled"


def test_unscorable_held_rows_cannot_be_cherry_picked_away():
    rows = samples()
    rows[-1].update(remaining=None, strength=.5)
    diagnostics = sm.diagnostics(rows, "main")
    assert diagnostics["sides"]["short"]["days"] == 60
    assert diagnostics["sides"]["short"]["blocks"][-1] is None
    assert sm.fit(rows, "main") is None


def test_prequential_no_future_leakage_and_no_signal_or_reversed_tail_rejected():
    rows = samples()
    original = sm.diagnostics(rows, "main")
    assert original["promotion_eligible"] is False
    long = original["sides"]["long"]
    assert long["passed"] and len(long["blocks"]) == 4
    assert long["signals"]["remaining"]["omission_gain"] > 0
    assert long["signals"]["remaining"]["tested_blocks"] == 4
    assert long["signals"]["strength"]["omission_gain"] is None
    assert long["signals"]["strength"]["tested_blocks"] == 0
    for r in rows[-60:]:
        if r["side"] == "long":
            r["remaining"] = 1 - r["remaining"]
    edited = sm.diagnostics(rows, "main")
    assert edited["sides"]["short"] == original["sides"]["short"]
    assert edited["sides"]["long"]["blocks"][:-1] == long["blocks"][:-1]
    assert edited["sides"]["long"]["blocks"][-1]["target_gain"] < 0
    assert sm.fit(rows, "main") is None
    for r in rows:
        r["remaining"] = .3
    assert sm.fit(rows, "main") is None
    assert sm.fit([dict(r, outcome="stop") for r in samples()], "main") is None


def test_close_credit_only_when_profitable_and_missed_target():
    rows = samples()
    for r in rows:
        r["retention"] = float(r["outcome"] == "neither")
    for tier in sm.TARGET:
        m = sm.fit(rows, tier)
        i = sm.FIELDS.index("retention") + 1
        for side in sm.SIDES:
            assert m["sides"][side]["pool"]["close"][i] > 0
        losses = sm.fit([dict(r, net_return=-.1) for r in rows], tier)
        assert all(not any(side["pool"]["close"]) for side in losses["sides"].values())
    row = dict(outcome="neither", net_return=.02)
    assert sm._labels(row, "main")[1] < sm._labels(row, "fallback")[1]
    assert sm._labels(dict(row, outcome="target"), "main") == (1., 0.)
    assert sm._labels(dict(row, outcome="stop"), "main") == (0., 0.)


def test_recurring_losses_require_repetition_and_diversity():
    rows = samples()
    for r in rows:
        r["exhaustion"] = .4 if r["outcome"] == "stop" else 0.
    diag = sm.diagnostics(rows, "fallback")
    for side in sm.SIDES:
        losses = diag["sides"][side]["recurring_losses"]
        assert list(losses) == ["exhaustion"]
        assert all(p["losing_days"] == 30 for p in losses["exhaustion"]["periods"])
    for r in rows[-180:]:
        if r["outcome"] == "stop":
            r["symbol"] = "ONE"
    for side in sm.diagnostics(rows, "fallback")["sides"].values():
        assert not side["recurring_losses"]
    early = sm.diagnostics(rows[:6], "fallback")["sides"]["long"]
    assert early["days"] == early["signals"]["exhaustion"]["days"] == 1
    assert not early["passed"] and not early["recurring_losses"]


def test_dense_collinearity_compact_and_missing_inputs_abstain():
    rows = samples()
    rng = random.Random(1)
    for r in rows:
        for name in sm.FIELDS[1:]:
            r[name] = r["remaining"] if rng.random() < .8 else rng.random()
    table = sm.fit(rows, "main")
    assert sm.valid(table, "main")
    assert len(json.dumps(table, allow_nan=False)) < 24000
    ok = ("long", rows[0])
    assert sm.choose(table, [ok, ok]) is None
    for bad in (None, [], {}, ("long", {}), ("unknown", rows[0]),
                ("short", dict(remaining=float("inf"), regime="unknown")),
                ("short", dict(remaining=True, regime="up"))):
        assert sm.choose(table, [ok, ok, bad]) is None
    sparse = sm.fit(samples(), "main")
    assert sm.explain(sparse, "short", dict(matched_volume=.5, regime="up")) is None


def test_closed_schema_rejects_tampering_and_invalid_numbers():
    table = sm.fit(samples(), "main")
    for invalid in (True, 2, float("nan"), float("inf"), "0.1", 10 ** 1000, None):
        t = deepcopy(table)
        t["sides"]["short"]["pool"]["target"][1] = invalid
        assert not sm.valid(t, "main")
        assert sm.explain(t, "long", samples(1)[0]) is None
    for path, invalid in ((("fields",), ["net_return"]), (("tier",), "fallback"),
                          (("sides", "short", "days"), True), (("version",), "v2"),
                          (("sides", "short", "pool", "mean", 0), None),
                          (("sides", "long", "regimes", "up", "target", 0), .2),
                          (("sides", "long", "regimes", "up", "days"), 61),
                          (("sides", "short", "regimes", "unknown"), {})):
        t = deepcopy(table)
        obj = t
        for k in path[:-1]:
            obj = obj[k]
        obj[path[-1]] = invalid
        assert not sm.valid(t, "main")
