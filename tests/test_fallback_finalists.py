"""Counterfactual-only diagnostics on first nominations with the existing paper bracket."""
from datetime import timedelta
import json
from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest
import recorded_days as rd

from god_help_tradebot import fallback_history as history, fallback_study, shadow_capture
from god_help_tradebot.fallback import FallbackPick
from god_help_tradebot.fallback_features import FIELDS, features
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.shadow_capture import CaptureDay
from test_fallback_comparison import pick, run
from test_fallback_history import Archive, CONFIG, path_at
from test_fallback_study import CLOSE, SESSION, START, at, frame


def evidence(sign):
    return dict(active=True, matched_volume=1.2, volume_pulse=2., prior_session_range=12,
                trend=.8 * sign, signed_activity=.95 * sign, market_strength=sign,
                long_drawdown=.008, short_drawdown=.008, sampled_high=10.2, sampled_low=9.8,
                previous=10 - sign * .1, last_move=sign * .1, interval_vwap_proxy=10 - sign * .2,
                opening_high=10., opening_low=10.)


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_symmetric_inputs_and_shortened_session_horizon(side, sign):
    def values(when=START, spread_pct=.2, volume=1_000_000, **changes):
        return features(side, dict(evidence(sign), **changes), when, SESSION, price=10., high=10.4, low=9.6,
                        volume=volume, spread_pct=spread_pct)

    base = values()
    assert set(base) == set(FIELDS) and all(0 < v < 1 for v in base.values())
    assert base["remaining"] > values(when=SESSION.exit_time - timedelta(seconds=1))["remaining"]
    assert values(prior_session_range=2)["remaining"] == 0.
    assert values(prior_session_range=None)["remaining"] is None
    assert base["safety"] > values(long_drawdown=.1, short_drawdown=.1)["safety"]
    assert base["safety"] > values(spread_pct=1.)["safety"]
    assert base["safety"] > values(volume=10000)["safety"]
    assert base["persistence"] > values(volume_pulse=.5, matched_volume=.6)["persistence"]
    assert base["persistence"] > values(signed_activity=-.95 * sign, market_strength=-sign)["persistence"]
    assert base["retention"] > values(interval_vwap_proxy=10 + sign * .2)["retention"]
    assert base["retention"] > values(interval_vwap_proxy=10 - sign * 1.)["retention"]
    assert values(active=False, prior_session_range=None) == dict.fromkeys(FIELDS)


@pytest.mark.parametrize("side,sign", [("long", 1), ("short", -1)])
def test_m5_prefix_is_frozen_before_the_label_or_ambiguous_bar(side, sign):
    def replay(next_bar):
        stock = history.StockHistory()
        for days in (4, 3, 2, 0):
            bell = SESSION.market_open - timedelta(days=days)
            tape = path_at(bell, sign, 10_000 if days else 30_000)
            if not days:
                tape[START.timestamp()] = next_bar
            stock.add(Archive(), "ABC", tape, bell, bell + (CLOSE-SESSION.market_open) - history.INTERVAL,
                      not days, (10, 10, 10, 10, 10), 12., {}, CONFIG)
        return history.compare(stock.records, stock.days, None, warmup=0)

    good = replay((10., 10.6 if sign > 0 else 10., 9.4 if sign < 0 else 10., 10., 100_000))
    ambiguous = replay((10., 10.7, 9.3, 10., 1))
    assert all("finalist" not in r for r in good["forward_rows"])
    assert {r["group"] for r in good["finalists"]} == {side, "joint"}
    for a, b in zip(good["finalists"], ambiguous["finalists"], strict=True):
        assert a == dict(b, outcome="target") and b["outcome"] == "stop"
        assert all(0 < a[k] <= 1 for k in FIELDS)
        assert a["time"] == START.isoformat() and a["net_return"] is None and b["gave_back"] is None


def test_fixed_clock_keeps_thin_first_slate_and_side_specific_first_times():
    day = START.date().isoformat()
    first = dict(day=day, symbol="AAA", side="long", score=.7, volume=1000, minutes=15, strategy="breakout",
                 outcome="unmeasured", ambiguous_stop=False, last_mark=None)
    later = dict(first, symbol="BBB", minutes=30, score=.9, outcome="target")
    short = dict(later, symbol="CCC", side="short", outcome="neither", last_mark=.032)
    result = history.compare([later, short, first], [day], None)
    slate = {r["group"]: r for r in result["finalists"]}
    assert len(result["finalists"]) == 3
    assert slate["joint"]["symbol"] == slate["long"]["symbol"] == "AAA"
    assert slate["joint"]["outcome"] == "unmeasured" and slate["long"]["net_return"] is None
    assert slate["short"]["time"] == at(900).isoformat() and slate["short"]["net_return"] == .032


def test_old_tape_can_use_observed_path_but_cannot_create_a_session_range_or_outcome(tmp_path):
    archived = pick()
    archived["evidence"].update(evidence(1))
    archived["evidence"].update(remaining=1., prior_session_range=12.)
    result = run(tmp_path, [frame(0, [archived])])
    for r in result["finalists"]:
        assert r["outcome"] == "unmeasured" and r["net_return"] is None
        assert r["remaining"] is None
        assert all(0 < r[k] <= 1 for k in ("retention", "safety", "persistence"))


def test_post_entry_has_own_cohort_missing_short_borrow_and_no_winner_replacement(tmp_path):
    a = pick("AAA", side="short")
    b = pick("BBB", rank=1, joint=2)
    c = pick("CCC", rank=2, joint=3, watched=False)
    rows = [frame(0, [c, b, a], [(p["symbol"], 10.) for p in (a, b, c)], post_entry=True),
            frame(1, [pick("NEW")], [("NEW", 10.)], post_entry=True),
            frame(2, books=[("AAA", 9.), ("BBB", 10.2), ("CCC", 11.), ("NEW", 11.)]),
            frame(3, books=[("BBB", 9.7)])]
    result = run(tmp_path, rows)
    assert {r["group"] for r in result["finalists"]} == {"post_joint", "post_long", "post_short"}
    slate = [r for r in result["finalists"] if r["group"] == "post_joint"]
    assert [(r["rank"], r["symbol"], r["outcome"]) for r in slate] == [
        (1, "AAA", "unmeasured"), (2, "BBB", "stop"), (3, "CCC", "unmeasured")]
    assert slate[0]["net_return"] is slate[0]["gave_back"] is slate[2]["net_return"] is None
    assert slate[1]["net_return"] < 0 and slate[1]["gave_back"] is True


def test_saved_observations_survive_restart_and_first_book_cannot_change_features(tmp_path):
    data, root = tmp_path / "data", tmp_path / "root"
    day = CaptureDay(data, SESSION)
    stock = MarketSnapshot(**rd.snapshot_row("ABC", 10, 500_000))
    pick1 = FallbackPick(stock, "long", "continuation", .7, dict(evidence(1), joint_rank=1, side_rank=1))
    day.fallback(START, START, [pick1])
    CaptureDay(data, SESSION).fallback(at(1), at(1), [pick1])
    signal, = map(json.loads, day.fallback_path.read_bytes().splitlines())
    assert signal["picks"][0]["signal_high"] == 11 and signal["picks"][0]["signal_low"] == 9

    def replay(entry, final):
        rd.write_lines(data / "fallback", START.date(), [signal, frame(1, books=[("ABC", entry)]),
                                                        frame(3, books=[("ABC", final)])])
        report = fallback_study.build(root, data, CLOSE)
        assert len(report["finalists"]) == 2
        return report["finalists"][0]

    win, loss = replay(10., 10.6), replay(10.3, 9.7)
    assert win["outcome"] == "target" and win["net_return"] > 0 and win["gave_back"] is False
    assert loss["outcome"] == "stop" and loss["net_return"] < 0 and loss["gave_back"] is None
    assert all(win[k] == loss[k] and win[k] is not None for k in FIELDS)


def test_after_entry_survey_reuses_only_validated_seed_ranges_after_freezing_ranks(monkeypatch):
    def scan(*args, **kwargs):
        return SimpleNamespace(next_offset=1, snapshots=[
            MarketSnapshot(**rd.snapshot_row("ABC", 10.2, 140_000), open_price=10.)])
    monkeypatch.setattr(shadow_capture, "datetime", SimpleNamespace(now=lambda _: START))
    monkeypatch.setattr(shadow_capture, "_market_only", lambda _: object())
    monkeypatch.setattr(shadow_capture, "discover_market_snapshots", scan)

    def replay(day):
        survey = shadow_capture._PostEntry(None, SESSION, Queue(), Event())
        for i in range(2):
            snap = MarketSnapshot(**rd.snapshot_row("ABC", 10 + i/10, 100_000 + 20_000*i, day), open_price=10.)
            survey.seed(at((i-2)*60), [snap])
        alive = iter((True, True, False))
        survey._run(CONFIG, SimpleNamespace(is_alive=lambda: next(alive)))
        _, _, _, picks, _ = survey.events.get_nowait()
        return next(p for p in picks if p.evidence.get("joint_rank") == 1)

    current, stale = replay(START.date()), replay(START.date() - timedelta(days=1))
    assert current.score == stale.score and current.strategy == stale.strategy
    assert "seed_range" not in stale.evidence and current.evidence["prior_session_range"] is None
    values = current.evidence["seed_range"]
    assert values == dict(observed_at=at(-60).isoformat(), prior_session_range=30.)
    def room(seed):
        return features(current.side, current.evidence, START, SESSION, price=10.2, low=9., high=11.,
                        volume=140_000, seed=seed)["remaining"]
    assert room(values) > 0 and room(dict(values, observed_at=at(1).isoformat())) is None
