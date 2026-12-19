"""The fallback study only sees independently observed, timestamped paper inputs."""
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
import json
from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest
import recorded_days as rd

from god_help_tradebot import fallback_study as study
from god_help_tradebot import shadow_capture as sc
from god_help_tradebot import shadow_study
from god_help_tradebot.broker import WebullSessionConfig
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.fallback import FallbackPick
from god_help_tradebot.paper import Quote
from god_help_tradebot.recorder import list_recorded_days
from god_help_tradebot.schedule import get_trading_session
from god_help_tradebot.screen import MarketSnapshot

DAY = date(2025, 11, 28)
START = rd.at(DAY, "09:45:00")
CLOSE = rd.at(DAY, "13:00:00")
SESSION = get_trading_session(DAY)


def at(seconds):
    return START + timedelta(seconds=seconds)


def leader(symbol="ABC", side="long", strategy="reversal", score=.8):
    return dict(symbol=symbol, strategy=strategy, side=side, score=score)


def frame(seconds, picks=(), books=(), **extra):
    when = at(seconds)
    row = dict(time=when.isoformat(), picks=list(picks), promotion_eligible=False,
               quotes=[rd.quote_row(sym, px, when) for sym, px in books])
    return {**row, **extra}


def run(tmp_path, rows):
    data, root = tmp_path / "data", tmp_path / "research"
    tape = rd.write_lines(data / "fallback", DAY, rows)
    recorded = tape.read_bytes()
    report = study.build(root, data, CLOSE)
    assert report["status"] == "audited" and report["days"] == 1
    assert not report["promotion_eligible"] and tape.read_bytes() == recorded
    saved = json.loads((root / "shadow" / "fallback" / f"{DAY}.json").read_bytes())
    assert not saved["promotion_eligible"] and all(not r["promotion_eligible"] for r in saved["rows"])
    assert not list_recorded_days(data)
    return report["strategies"], {(r["strategy"], r["arm"], r["side"]): r for r in saved["rows"]}


@pytest.mark.parametrize("side,price,entry,target,stop", [
    ("long", 10.45, "10.0020", "10.41", "9.81"),
    ("short", 9.55, "9.9980", "9.59", "10.19"),
])
def test_walks_each_strategy_from_its_first_leader_on_exact_sides_and_stressed_costs(
        tmp_path, side, price, entry, target, stop):
    picks = [leader(side=side, strategy=name) for name in ("reversal", "continuation", "breakout", "paradox")]
    borrow = dict(ABC=dict(asof=at(-60).isoformat(), source="known_locate", shortable=True))
    initial = frame(0, picks, borrow=borrow)
    initial["quotes"] = [rd.quote_row("ABC", 9.99 if side == "long" else 10.01, START, spread=.02)]
    table, paths = run(tmp_path, [
        initial,
        frame(1, [leader("OTHER", side=side, score=.99)], [("OTHER", 10)]),
        frame(5, books=[("ABC", price)]),
        frame((CLOSE - START).total_seconds() - 60, books=[("ABC", 10.05)]),
    ])
    for pick in picks:
        row = paths[pick["strategy"], "bracket", side]
        assert row["symbol"] == "ABC" and Decimal(row["entry"]) == Decimal(entry)
        assert (row["exit"], row["target"], row["stop"]) == ("target", target, stop)
        assert row["net_per_share"] == pytest.approx(abs(float(entry) - float(target)) - .01)
        metrics = table[pick["strategy"]]["bracket"][side]
        assert metrics["covered_sessions"] == metrics["net_win_rate"] == 1
    hold = paths["paradox", "close_only", side]
    assert "target" not in hold and "stop" not in hold and hold["exit"] == "closing_minute"
    assert hold["path_gap"] and not table["paradox"]["close_only"][side]["paired_sessions"]


@pytest.mark.parametrize("side,price", [("long", 9.75), ("short", 10.25)])
def test_print_stop_waits_for_exit_depth_at_or_after_receipt(tmp_path, side, price):
    _, paths = run(tmp_path, [
        frame(0, [leader(side=side)], [("ABC", 10)]),
        frame(3, trades=[dict(symbol="ABC", price=price, asof=at(1).isoformat(), volume=100)]),
        frame(4, quotes=[rd.quote_row("ABC", 10, at(2))]),
        frame(5, books=[("ABC", price)]),
    ])
    row = paths["reversal", "bracket", side]
    assert row["exit"] == "stop" and row["exit_time"] == at(5).isoformat()
    assert row["net_per_share"] < -.25


def test_late_comparison_uses_fresh_leader_and_identical_clock_for_exit_alternatives(tmp_path):
    tape = [
        frame(0, [leader("FIRST")], [("FIRST", 10)]),
        frame(1, books=[("FIRST", 10.23)]),
        frame(2, books=[("FIRST", 9.99)]),
        frame(3, books=[("FIRST", 10.5)]),
        frame(899, [leader("EARLY")], [("EARLY", 10)]),
        frame(900, [leader("LATE"), leader("WORSE", score=.1)], [("LATE", 10)]),
        frame(903, books=[("LATE", 9.7)]),
    ]
    table, paths = run(tmp_path, tape)
    for name in ("breakeven", "trailing"):
        r = paths["reversal", name, "long"]
        assert r["amended_at"] == at(1).isoformat() and r["exit"] == "stop"
        assert r["exit_time"] == at(2).isoformat() and r["entry_time"] == START.isoformat()
    assert paths["reversal", "bracket", "long"]["exit"] == "target"
    assert paths["reversal", "after_10", "long"]["symbol"] == "LATE"
    late = table["reversal"]["after_10"]["long"]
    assert late["paired_sessions"] == 1 and late["paired_net_delta_per_share"] < 0


def test_late_first_signal_is_not_two_samples_and_short_borrow_cannot_be_backdated(tmp_path):
    known_later = {"ABC": dict(shortable=True, source="broker", asof=at(5400).isoformat(),
                               available_at=at(5401).isoformat())}
    table, paths = run(tmp_path, [
        frame(5400, [leader(side="short", strategy="participation")], [("ABC", 10)], borrow=known_later),
        frame(5405, [leader(side="short", strategy="participation")], [("ABC", 9.5)], borrow=known_later),
    ])
    row = paths["participation", "bracket", "short"]
    assert row["borrow"] == "unknown" and row["exit"] == "target"
    assert "after_10" not in table["participation"]
    result = table["participation"]["bracket"]["short"]
    assert result["unverified_borrow"] == 1 and result["covered_paths"] == 0
    assert result["net_win_rate"] is result["equal_day_target_rate"] is None


def test_30_minute_stall_and_closing_comparisons_require_continuous_coverage(tmp_path):
    table, paths = run(tmp_path, [
        frame(0, [leader()], [("ABC", 10)]),
        *(frame(n, books=[("ABC", 10)]) for n in range(30, 1801, 30)),
        frame(1805, books=[("ABC", 10.5)]),
    ])
    assert paths["reversal", "stalled", "long"]["exit"] == "stalled"
    assert table["reversal"]["stalled"]["long"]["paired_sessions"] == 1
    assert paths["reversal", "bracket", "long"]["exit"] == "target"


def test_missing_and_delayed_evidence_never_rotates_into_a_later_winner(tmp_path):
    table, paths = run(tmp_path, [
        frame(-10, books=[("ABC", 10)]),
        frame(0, [leader("XYZ", score=.1), leader()], [("XYZ", 10)]),
        frame(1, [leader("XYZ")], [("XYZ", 14)]),
        frame(2, quotes=[rd.quote_row("ABC", 10, at(-1))]),
        frame(3, quotes=[rd.quote_row("ABC", 10, None)]),
        frame(4, quotes=[rd.quote_row("ABC", 10, at(5))]),
        frame(5, quotes=[rd.quote_row("ABC", 10, at(5), size=0)]),
        frame(6, quotes=[dict(rd.quote_row("ABC", 10, at(5)), inferred=True)]),
        frame(7, books=[("ABC", 10)], delayed=True),
        frame(8, books=[("ABC", 10)], promotion_eligible=True),
        frame(9, books=[("ABC", 10)], synthetic=True),
        frame(31, books=[("ABC", 10)]),
    ])
    assert paths["reversal", "bracket", "long"]["status"] == "no_entry_book"
    assert table["reversal"]["bracket"]["long"]["missing_books"] == 1


def test_archive_completion_budget_revision_and_source_separation(tmp_path):
    data, root = tmp_path / "data", tmp_path / "root"
    rows = [frame(0, [leader()], [("ABC", 10)])]
    rd.write_lines(data / "fallback", DAY, rows)
    assert study.build(root, data, at(30))["status"] == "waiting_for_data"
    pending = study.build(root, data, CLOSE, seconds=0)
    assert pending["pending_days"] == [DAY.isoformat()] and not pending["strategies"]
    first = study.build(root, data, CLOSE)
    assert first["strategies"]["reversal"]["bracket"]["long"]["unresolved"] == 1
    assert study.build(root, data, CLOSE, seconds=0) == first
    rd.write_lines(data / "fallback", DAY, rows + [frame(1, books=[("ABC", 10.5)])])
    updated = shadow_study.refresh(root, data, CLOSE + timedelta(minutes=30))
    assert updated["fallback_research"]["strategies"]["reversal"]["bracket"]["long"]["net_win_rate"] == 1
    assert updated["recorded_days"] == updated["historical_sessions"] == updated["forward"]["distinct_sessions"] == 0
    assert not (root / "promotion.json").exists()
    rd.write_lines(data / "fallback", DAY, [frame(-60, [leader()])])
    result = study.build(root, data, CLOSE)
    assert result["invalid_days"] == [DAY.isoformat()] and not result["strategies"]


def test_capture_freezes_each_strategy_slot_across_restarts_and_isolates_the_stream(tmp_path):
    capture = sc.CaptureDay(tmp_path, SESSION)
    stock = MarketSnapshot(**rd.snapshot_row("ABC", 10, 400_000))
    pick = FallbackPick(stock, "long", "reversal", .8, {"trend": .95})
    other = replace(pick, snapshot=replace(stock, symbol="OTHER"))
    capture.fallback(START, at(-61), [pick])
    assert not capture.fallback_path.exists()
    capture.fallback(START, START, [pick])
    restarted = sc.CaptureDay(tmp_path, SESSION)
    restarted.fallback(at(1), at(1), [other])
    assert restarted.stream_roster() == {"ABC": START}
    quote = Quote("ABC", Decimal("10"), Decimal("10"), Decimal("10"), Decimal(1), Decimal(1), asof=at(1))
    restarted.books(at(1), [quote, replace(quote, symbol="OTHER")], {})
    restarted.stream_sample(frame(32, books=[("ABC", 9)]), True)
    restarted.stream_sample(frame(33, books=[("ABC", 11)]), False)
    restarted.fallback(at(900), at(900), [other])
    assert restarted.stream_roster() == {"ABC": START, "OTHER": at(900)}
    assert not restarted.path.exists() and not restarted.delayed.exists()
    roster, rest, stream, second = map(json.loads, restarted.fallback_path.read_bytes().splitlines())
    assert roster["picks"][0]["clock"] == "first" and second["picks"][0]["clock"] == "after_10"
    assert len(rest["quotes"]) == 1 and rest["source"] == "webull_sandbox_rest"
    assert not stream["delayed"] and not rest["promotion_eligible"]
    assert not list_recorded_days(tmp_path)


def test_monitor_handoff_to_the_writer_requires_no_extra_quote_requests(tmp_path):
    capture = sc.ShadowCapture(tmp_path, WebullSessionConfig())
    capture.day, capture.events = DAY, Queue()
    stock = MarketSnapshot(**rd.snapshot_row("ABC", 10, 400_000))
    pick = FallbackPick(stock, "long", "continuation", .7, {})
    capture.fallback(START, START, [pick])
    capture.books(START, [])
    assert capture.events.get_nowait() == ("fallback", START, START, (pick,))
    assert capture.events.get_nowait() == ("books", START, (), {})
    capture.close()
    capture.fallback(START, START, [pick])
    assert capture.events.empty()


def test_survey_starts_once_after_confirmation_on_a_data_only_worker(tmp_path, monkeypatch):
    config = regular_session_strategy(BotConfig())
    probe = sc.ShadowCapture(tmp_path, WebullSessionConfig(account_id="private"))
    feed = SimpleNamespace(session=SimpleNamespace(data_client=object()))
    calls = []
    def market_only(c):
        assert c.sandbox_mode and not c.live_mode and not c.account_id
        return feed
    def scan(client, strategy, **opts):
        assert client is feed and strategy == config and opts["allow_shorts"] and opts["allow_price_fallback"]
        assert not hasattr(client.session, "trade_client") and "buying_power" not in opts
        calls.append(opts["now"])
        return SimpleNamespace(next_offset=1, snapshots=[MarketSnapshot(**rd.snapshot_row("ABC", 10.2, 140_000),
                                                                       open_price=10)])
    monkeypatch.setattr(sc, "datetime", SimpleNamespace(now=lambda _: START))
    monkeypatch.setattr(sc, "_market_only", market_only)
    monkeypatch.setattr(sc, "discover_market_snapshots", scan)
    probe.writer = SimpleNamespace(is_alive=lambda: True)
    probe.day = DAY
    probe.survey = sc._PostEntry(probe.config, SESSION, probe.events, probe.stop)
    for i in (0, 1):
        probe.seed(at((i-2)*60), [MarketSnapshot(**rd.snapshot_row("ABC", 10 + i/10, 100_000 + 20_000*i),
                                                open_price=10)])
    assert not calls and probe.survey.worker is None
    try:
        probe.after_entry(START, config)
        worker = probe.survey.worker
        probe.after_entry(START, config)
        assert probe.survey.worker is worker and worker.daemon
        kind, when, observed, picks, post_entry = probe.events.get(timeout=2)
        assert post_entry and kind == "fallback" and when == observed == START
        assert any(p.strategy == "continuation" and p.side == "long" for p in picks)
        assert calls == [START] and not probe.survey.seeds
    finally:
        probe.close()
        probe.survey.worker.join(2)
        assert not probe.survey.worker.is_alive()


def test_survey_respects_throttle_retries_once_per_minute_and_stops_at_1105(monkeypatch, caplog):
    now = rd.at(DAY, "10:57:00")
    times = []
    class Clock:
        @staticmethod
        def wait(seconds):
            nonlocal now
            now += timedelta(seconds=seconds)
        is_set = staticmethod(lambda: False)
    def scan(*args, **kwargs):
        times.append(kwargs["now"])
        if len(times) == 1:
            raise RuntimeError("HTTP 429 private_diagnostic")
        return SimpleNamespace(snapshots=[], next_offset=0)
    monkeypatch.setattr(sc, "datetime", SimpleNamespace(now=lambda _: now))
    monkeypatch.setattr(sc, "_market_only", lambda _: object())
    monkeypatch.setattr(sc, "discover_market_snapshots", scan)
    worker = sc._PostEntry(WebullSessionConfig(), SESSION, Queue(), Clock())
    worker._run(regular_session_strategy(BotConfig()), SimpleNamespace(is_alive=lambda: True))
    assert [t.strftime("%H:%M") for t in times] == ["10:57", "11:02", "11:03", "11:04"]
    assert "private_diagnostic" not in caplog.text and "retry in 5 min" in caplog.text
    off = sc._PostEntry(WebullSessionConfig(), SESSION, Queue(), Event())
    off.start(now, regular_session_strategy(BotConfig()), SimpleNamespace(is_alive=lambda: True))
    assert off.worker is None
