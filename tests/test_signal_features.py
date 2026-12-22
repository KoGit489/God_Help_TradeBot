"""Pre-entry features, matched windows and paper/replay equivalence."""
from dataclasses import replace
from datetime import timedelta
import json
from math import isfinite

import pytest

from god_help_tradebot import signal_features as sf
from god_help_tradebot.backtest import _snapshot_from
from god_help_tradebot.fallback import FallbackEngine
from god_help_tradebot.fallback_features import features as fallback_inputs
from god_help_tradebot.finalist_models import FEATURES
from god_help_tradebot.patterns import Bar
from god_help_tradebot.ranking_runtime import main_inputs
from god_help_tradebot.recorded_history import _clean_snapshot
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.schedule import get_trading_session
from god_help_tradebot.selection_signals import REACH_RULES, SELECTION_RULES, calculate, validate, without_signals
from god_help_tradebot.shadow_capture import CaptureDay
from test_fallback import BELL, CONFIG, at, snap


SESSION = get_trading_session(BELL.date())


def check(row):
    assert set(row) == {*sf.FIELDS, "regime"}
    assert len(set(sf.FIELDS)) == len(sf.FIELDS)
    assert row["regime"] in sf.REGIMES
    for field in sf.FIELDS:
        value = row[field]
        assert value is None or type(value) is float and isfinite(value) and 0 <= value <= 1


def matched(when, sign=1):
    return dict(benchmark_return_pct=sign, market_relative_strength=2 * sign, same_time_relative_volume=2,
                selection_asof=when.isoformat(), selection_rules=SELECTION_RULES, selection_history_days=3,
                prior_session_range=40, premarket_range=50, reach_asof=BELL.isoformat(), reach_rules=REACH_RULES)


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
@pytest.mark.parametrize("live", [True, False])
def test_main_mirrors_sides_and_existing_features_without_book_or_outcome_leakage(side, sign, live):
    s = snap(10, 0, day_low=7 if sign > 0 else 9, day_high=11 if sign > 0 else 13,
             live_quote_available=live, **matched(BELL, sign))
    data = SessionRecorder._snapshot_to_dict(s)
    data.update(outcome="target", last_mark=99, rank=6)
    restored = _snapshot_from(_clean_snapshot(data, BELL, BELL), when=BELL)
    row = sf.main(s, side)
    check(row)
    assert restored == s and row == sf.main(restored, side)
    assert {k: row[k] for k in FEATURES} == main_inputs(s, side)
    assert row["regime"] == "up"
    assert row["matched_volume"] == row["relative_volume"] == pytest.approx(2/3)
    assert row["strength"] == pytest.approx(.5 + .5 * 2/12)
    assert row["volume_strength"] == pytest.approx(row["strength"] * 2/3)
    assert row["extension"] == pytest.approx(.5)
    assert row["weak_survival_extension"] == pytest.approx(.5 * (1 - row["safety"]))
    assert row["failed_breakout"] is None and row["rejection_proxy"] == pytest.approx(.25)
    assert row["exhaustion"] == pytest.approx(1/7)
    opposite = sf.main(s, "short" if sign == 1 else "long")
    assert opposite["regime"] == "down"
    assert opposite["strength"] == pytest.approx(1 - row["strength"])
    assert opposite["rejection_proxy"] == pytest.approx(1 - row["rejection_proxy"])


def test_regime_uses_complete_window_both_benchmarks_and_percentage_points_only():
    def bars(close):
        return [Bar(at(i).isoformat(), 100, 110, 90, close, 100) for i in (0, 5, 10)]

    when = at(15)
    market = {"SPY": bars(101), "QQQ": bars(102)}
    values = calculate(bars(103), market, when)
    assert values["benchmark_return_pct"] == pytest.approx(1.5)
    assert values["market_relative_strength"] == pytest.approx(1.5)
    stock = snap(9, 15, open_price=12, change_percent=-40, **values)
    assert sf.main(stock, "long")["regime"] == "up"
    # Later market prices are irrelevant to this nomination.
    market["SPY"].append(Bar(when.isoformat(), 102, 102, 1, 2, 100000))
    assert calculate(bars(103), market, when) == values
    market["QQQ"].pop()
    missing = calculate(bars(103), market, when)
    assert missing["benchmark_return_pct"] is missing["market_relative_strength"] is None
    assert without_signals(stock).benchmark_return_pct is None
    for benchmark in (None, -.25, .25, 0, .251, -.251):
        row = sf.main(replace(stock, benchmark_return_pct=benchmark), "long")
        expected = {None: "unknown", .251: "up", -.251: "down"}.get(benchmark, "neutral")
        assert row["regime"] == expected
    legacy = SessionRecorder._snapshot_to_dict(stock)
    del legacy["benchmark_return_pct"]
    old = sf.main(_snapshot_from(legacy, when=when), "long")
    assert old["regime"] == "unknown" and old["strength"] is not None


def premarket():
    return [Bar(at(i).isoformat(), 10., 11., 9., 10., 500) for i in range(-330, 0, 5)]


@pytest.mark.parametrize("side,high,low,held", [("long", 12., 9., 11.5), ("short", 11., 8., 8.5)])
def test_real_main_break_rejections_only_after_the_final_completed_premarket_bar(side, high, low, held):
    bars = premarket()
    opposite = "short" if side == "long" else "long"
    for close, expected in ((10., 1.), (held, 0.)):
        bars[-1] = replace(bars[-1], high=high, low=low, close=close)
        values = calculate(bars, {}, BELL)
        # No need for an ETF or prior-day observation to verify a level test.
        assert values["market_relative_strength"] is values["same_time_relative_volume"] is None
        s = validate(snap(10, 0, **values), BELL)
        row = SessionRecorder._snapshot_to_dict(s)
        replay = _snapshot_from(_clean_snapshot(row, BELL, BELL), when=BELL)
        assert sf.main(replay, side)["failed_breakout"] == expected
        assert sf.main(replay, opposite)["failed_breakout"] is None
        assert sf.main(without_signals(s), side)["failed_breakout"] is None
        with pytest.raises(ValueError):
            validate(s, BELL - timedelta(seconds=1))
        future = Bar(BELL.isoformat(), 10., 99., 1., 20., 999999)
        assert calculate([*bars, future], {}, BELL) == values
        for tape, when in ((bars, BELL - timedelta(seconds=1)), (bars[1:], BELL),
                           (bars + [replace(bars[-1], volume=23)], BELL),
                           (bars[:-1] + [replace(bars[-1], volume=0)], BELL),
                           ([future], at(5))):
            untested = calculate(tape, {}, when)
            assert untested["premarket_high_rejected"] is untested["premarket_low_rejected"] is None


def test_premarket_level_requires_three_earlier_traded_bars_and_real_crossing():
    bars = premarket()[:4]
    end = at(-310)
    for last in (bars[-1], replace(bars[-1], high=12., low=8.)):
        crossed = last.high > 11.
        values = calculate([*bars[:-1], last], {}, end)
        assert values["premarket_high_rejected"] is (True if crossed else None)
        assert values["premarket_low_rejected"] is (True if crossed else None)
        sparse = calculate([replace(bars[0], volume=0), *bars[1:-1], last], {}, end)
        assert sparse["premarket_high_rejected"] is sparse["premarket_low_rejected"] is None
    for when, flag in ((end, 0), (end, "False"), (at(-315), True), (at(5), False)):
        bad = snap(10, 0, premarket_high_rejected=flag, selection_rules=SELECTION_RULES, selection_asof=when.isoformat())
        with pytest.raises(ValueError):
            validate(bad, when)
        assert sf.main(bad, "long")["failed_breakout"] is None


def test_lab_refreshes_old_cache_and_matches_verified_archive_across_restart(tmp_path):
    from god_help_tradebot import strategy_lab as lab

    bars = premarket()
    bars[-1] = replace(bars[-1], high=12., low=8., close=11.5)
    directory = tmp_path / "bars"
    folder = directory / "ABC-M5"
    folder.mkdir(parents=True)
    payload = dict(source="Webull OpenAPI", adjustment="unadjusted", bars=[vars(bar) for bar in bars])
    (folder / "bars.json").write_text(json.dumps(payload))
    sigs = lab.folder_signatures(directory)
    cache = lab.LabCache(tmp_path / "cache", "test")
    cache.save(lab.FEATURES_FILE, {"ABC": dict(sig=sigs["ABC-M5"], days={BELL.toordinal(): [1, 10, 10]})})
    initial = lab.PremarketSignals(directory, sigs, cache)
    expected = calculate(bars, {}, BELL)
    assert expected["premarket_high_rejected"] is False and expected["premarket_low_rejected"] is True
    assert initial.features("ABC", BELL) == expected
    initial.flush()
    restored = lab.PremarketSignals(directory, sigs, cache)
    assert "ABC" in restored.table and restored.features("ABC", BELL) == expected and not restored.dirty


@pytest.mark.parametrize("sign", [1, -1])
def test_historical_fallback_uses_only_earlier_volume_and_completed_benchmark_bars(sign, monkeypatch):
    from god_help_tradebot import fallback_history as history
    from test_fallback_history import path_at

    class Archive:
        def _load(self, symbol):
            # A 09:45 start is too late to influence the 09:45 ranking.
            prices = [101. if symbol == "SPY" else 102.] * 3 + [40.]
            return ([at(i).timestamp() for i in (0, 5, 10, 15)],
                    [v for close in prices for v in (100., 110., 30., close, 1000.)])

    ranked = []
    rank = FallbackEngine.rank

    def inspect(engine, snapshots, when, config):
        if when == at(15):
            ranked.extend(snapshots)
        return rank(engine, snapshots, when, config)

    monkeypatch.setattr(FallbackEngine, "rank", inspect)
    stock = history.StockHistory()
    stock.history.extend((BELL + timedelta(days=i), {15: volume})
                         for i, volume in ((-4, 1000), (-3, 1000), (-2, 1000), (0, 90000), (1, 90000)))
    stock.add(Archive(), "ABC", path_at(BELL, sign), BELL, SESSION.exit_time, True,
              (10., 10., 10., 10., 1000.), 12., {}, CONFIG)
    pick, = ranked
    assert pick.benchmark_return_pct == pytest.approx(1.5)
    assert pick.market_relative_strength == pytest.approx(1.2 * sign - 1.5)
    assert pick.selection_history_days == 3 and pick.same_time_relative_volume == pytest.approx(90.03)


@pytest.mark.parametrize("change", [
    dict(benchmark_return_pct=float("nan")), dict(benchmark_return_pct=float("inf")),
    dict(benchmark_return_pct=True), dict(benchmark_return_pct=-100), dict(benchmark_return_pct="1"),
    dict(market_relative_strength=None), dict(selection_asof=at(5).isoformat()), dict(selection_rules="obsolete"),
])
def test_unverified_window_or_impossible_benchmark_is_not_recorded_evidence(change):
    bad = replace(snap(10, 0, **matched(BELL)), **change)
    with pytest.raises(ValueError):
        validate(bad, BELL)
    assert _clean_snapshot(SessionRecorder._snapshot_to_dict(bad), BELL, BELL) is None


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
@pytest.mark.parametrize("live", [True, False])
def test_real_fallback_sidecar_matches_live_both_sides_and_ignores_results(tmp_path, side, sign, live):
    engine = FallbackEngine()
    when = at(15)
    for minute, move in ((3, 0), (6, .3), (10, .1), (13, .15), (14, .2), (15, .4)):
        values = matched(when, sign) if minute == 15 else {}
        s = snap(10 + move * sign, minute, live_quote_available=live, **values)
        picks = engine.rank([s], at(minute), CONFIG)
    pick, = picks
    assert pick.side == side and pick.strategy == "breakout"
    day = CaptureDay(tmp_path, SESSION)
    day.fallback(when, when, [pick])
    raw, = json.loads(day.fallback_path.read_text())["picks"]
    row = sf.fallback(pick, when)
    check(row)
    assert sf.fallback_raw(raw, when) == row
    assert row["regime"] == "up" and row["strength"] == pytest.approx(.75)
    assert row["failed_breakout"] == 0.
    assert all(row[k] is not None for k in sf.FIELDS)
    assert {k: row[k] for k in FEATURES} == fallback_inputs(
        side, pick.evidence, when, SESSION, price=s.price, low=s.day_low, high=s.day_high,
        volume=s.volume, spread_pct=s.spread_percent if live else None)
    raw.update(outcome="stop", net_return=-.99, rank=5, score=0., signal_outcome=1.)
    raw["evidence"].update(side_rank=3, joint_rank=2, target_score=1., close_score=0., outcome="target")
    assert sf.fallback_raw(raw, when) == row
    raw["evidence"]["selection_asof"] = at(20).isoformat()
    stale = sf.fallback_raw(raw, when)
    assert stale["regime"] == "unknown" and stale["strength"] is stale["matched_volume"] is None


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_failure_requires_prior_cross_and_active_observation(side, sign):
    def get(**extra):
        evidence = dict(active=True, sampled_low=9.4, sampled_high=10.6, opening_low=9.5, opening_high=10.5)
        return sf.fallback_raw(dict(side=side, signal_price=10 + sign * .2, signal_low=9, signal_high=11,
                                    evidence=dict(evidence, **extra)), at(20))

    row = get()
    assert row["failed_breakout"] == 1. and row["rejection_proxy"] == pytest.approx(.4)
    assert get(active=False)["failed_breakout"] is None
    assert get(sampled_high=10.5, sampled_low=9.5)["failed_breakout"] is None
    assert get(opening_low=11)["failed_breakout"] is None
    assert get(opening_high=None)["failed_breakout"] is None
    assert get(sampled_low=11)["failed_breakout"] is None


def test_sparse_or_legacy_observations_do_not_invent_direction_range_volume_or_interactions():
    row = sf.main(snap(10, 0, average_volume=0, day_low=10, day_high=10), "long")
    assert all(row[key] is None for key in sf.FIELDS) and row["regime"] == "unknown"
    legacy = dict(side="short", evidence=dict(market_strength=-3, relative_volume=0, active=False,
                                              previous=10, last_move=1, prior_session_range=2))
    old = sf.fallback_raw(legacy, at(90))
    assert old["strength"] > .5 and old["regime"] == "unknown"
    assert all(old[key] is None for key in sf.FIELDS if key != "strength")
    for when in (BELL - timedelta(seconds=1), SESSION.exit_time, at(90).replace(tzinfo=None), None):
        assert sf.fallback_raw(legacy, when) == row
    for entry in (None, {}, [], {"side": "bad", "evidence": {}}, dict(side="long", evidence=None)):
        assert sf.fallback_raw(entry, at(90)) == row
    assert sf.main(None, "long") == sf.fallback(None, at(90)) == sf.main(snap(10, 0), 1) == row


@pytest.mark.parametrize("value", [None, True, -1., float("inf"), float("nan"), 1e300, 10**500, {}, "bad"])
def test_non_numeric_outliers_and_missing_observations_are_bounded_or_unavailable(value):
    stock = snap(10, 0, average_volume=value, market_relative_strength=value, same_time_relative_volume=value,
                 benchmark_return_pct=value, prior_session_range=50, premarket_range=40)
    data = dict(side="short", signal_low=8., signal_price=10., signal_high=12., signal_volume=value,
                evidence=dict(active=True, sampled_high=value, opening_low=value, relative_volume=value,
                              market_strength=value, matched_volume=value, short_drawdown=value))
    for row in (sf.main(stock, "long"), sf.fallback_raw(data, at(90))):
        check(row)
        if value != 1e300:
            assert row["matched_volume"] is row["relative_volume"] is row["volume_strength"] is None
        if value != -1 and value != 1e300:
            assert row["strength"] is None and row["regime"] == "unknown"
