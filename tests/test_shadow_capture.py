from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
import json
import logging
from queue import Queue
from threading import Event
from types import SimpleNamespace

import pytest

from god_help_tradebot import MonitorLoop, PaperBroker, shadow_capture as sc
from god_help_tradebot.broker import WebullSessionConfig
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.execution_evidence import observed_quote
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.paper import WEBULL_DEPTH_BASIS
from god_help_tradebot.recorder import SessionRecorder, list_recorded_days
from god_help_tradebot.schedule import EASTERN, get_trading_session
from god_help_tradebot.screen import MarketSnapshot, rank_opening_profiles
from god_help_tradebot.state import EquityPerformanceStore


NOW = datetime(2026, 11, 27, 9, 30, tzinfo=EASTERN)  # early close
SESSION = get_trading_session(NOW.date())
CONFIG = regular_session_strategy(BotConfig())


def snapshot(symbol, short=False, ready=True):
    return MarketSnapshot(symbol, 10, -7 if short else 3, 500000, 100000, 9.99, 10,
                          9.5 if short else 9, 11, prior_session_range=35 if ready else None,
                          premarket_range=40 if ready else None)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def test_roster_balances_both_sides_before_controls_and_records_overflow(tmp_path):
    entries = [snapshot(f"UP{i}") for i in range(11)] + [snapshot(f"DOWN{i}", True) for i in range(11)]
    entries += [snapshot("CTRL", ready=False), snapshot("OTHER", short=True, ready=False)]
    main = rank_opening_profiles(entries, CONFIG)
    capture = sc.CaptureDay(tmp_path, SESSION)
    capture.roster(NOW, NOW, main, entries, CONFIG)
    result = rows(capture.path)
    assert len(result) == len(entries)  # multiple long profiles are counted once
    assert Counter(r["side"] for r in result if r["watched"]) == {"short": 10, "long": 10}
    assert sum(r["main"] for r in result) == 22
    assert {r["symbol"] for r in result if not r["reach_ready"]} == {"CTRL", "OTHER"}
    assert not any(r["promotion_eligible"] for r in result)
    assert not list_recorded_days(tmp_path)
    # A later pass, including after restart, cannot cherry-pick a different rank.
    restarted = sc.CaptureDay(tmp_path, SESSION)
    restarted.roster(NOW + timedelta(seconds=20), NOW, main[::-1], entries[::-1], CONFIG)
    assert capture.watched == restarted.watched and rows(capture.path) == result


def test_controls_survive_an_empty_main_roster_and_use_the_opening_window_only(tmp_path):
    capture = sc.CaptureDay(tmp_path, SESSION)
    controls = [snapshot("UP", ready=False), snapshot("DOWN", True, False)]
    for when in (NOW - timedelta(seconds=1), NOW + timedelta(minutes=3)):
        capture.roster(when, when, [], controls, CONFIG)
    capture.roster(NOW, NOW - timedelta(seconds=61), [], controls, CONFIG)
    assert not capture.path.exists()
    capture.roster(NOW, NOW - timedelta(seconds=59), [], controls, CONFIG)
    assert set(capture.watched) == {"UP", "DOWN"}
    assert all(not r["main"] and not r["reach_ready"] for r in rows(capture.path))


def test_restart_keeps_first_roster_even_after_truncated_write(tmp_path):
    day = sc.CaptureDay(tmp_path, SESSION)
    day.roster(NOW, NOW, [], [snapshot("UP", ready=False)], CONFIG)
    with day.path.open("ab") as f:
        f.write(b'{"snapshot":')
    restarted = sc.CaptureDay(tmp_path, SESSION)
    restarted.roster(NOW, NOW, [], [snapshot("DOWN", True, False)], CONFIG)
    assert set(restarted.watched) == {"UP", "DOWN"}
    one, partial, two = day.path.read_text().splitlines()
    assert json.loads(one)["symbol"] == "UP" and json.loads(two)["symbol"] == "DOWN"
    assert partial == '{"snapshot":'


def test_immediate_opening_pick_keeps_original_roster_and_does_not_issue_shadow_orders(tmp_path, monkeypatch):
    recorder = SessionRecorder(tmp_path)
    seen = []
    recorder.shadow = SimpleNamespace(observe=lambda *args: seen.append(args))
    pre = NOW - timedelta(seconds=40)
    snapshots = [replace(snapshot("OPEN"), same_time_relative_volume=3), snapshot("ALT", True)]
    broker = PaperBroker(10000)
    loop = MonitorLoop(broker, CONFIG, recorder=recorder, now_provider=lambda: NOW, allow_entries=True,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "paper"))
    ranked = loop._ranked_profiles(snapshots)
    loop._opening_pick = (pre, ranked[0], snapshots)
    ordinary_calls = []
    def submit(pick, summary):
        ordinary_calls.append(pick)
        summary.entries.append(None)
    monkeypatch.setattr(loop, "_enter", submit)
    loop._maybe_enter(LoopSummary())
    assert len(ordinary_calls) == len(seen) == 1
    assert seen[0][:2] == (NOW, pre) and seen[0][3] == snapshots
    assert seen[0][3][0].same_time_relative_volume == 3
    primary = next(r for r in rows(recorder._path_for(NOW)) if r.get("snapshots"))
    assert all(s["same_time_relative_volume"] is None for s in primary["snapshots"])
    assert set(recorder.watched) == {"OPEN", "ALT"}


def test_shadow_failure_never_interrupts_the_primary_recorder(tmp_path, caplog):
    recorder = SessionRecorder(tmp_path)
    def reject(*args):
        raise OSError("secret diagnostic detail")
    recorder.shadow = SimpleNamespace(observe=reject)
    loop = MonitorLoop(PaperBroker(1000), CONFIG, recorder=recorder, now_provider=lambda: NOW,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "paper"))
    loop._record([snapshot(f"T{i}") for i in range(4)])
    assert len(recorder.watched) == 3
    assert "[shadow_gap]" in caplog.text and "secret diagnostic detail" not in caplog.text


def message(source=NOW):
    return SimpleNamespace(
        basic=SimpleNamespace(symbol="UP", timestamp=int(source.timestamp()*1000)),
        bids=[SimpleNamespace(price=Decimal("9.9998"), size=200)],
        asks=[SimpleNamespace(price=Decimal("10.02"), size=100)],
        time=source.isoformat(), price=Decimal("10.00"), volume=20)


@pytest.mark.parametrize("age,delayed", [(0, False), (30, False), (31, True), (900, True), (1200, True)])
def test_quote_and_trade_clocks_early_close_and_delay(age, delayed):
    stamp = SESSION.market_close - timedelta(seconds=2)
    received = stamp + timedelta(seconds=age)
    quote, late = sc._sample("quote", message(stamp), received, SESSION, {"UP": NOW})
    assert late is delayed and quote["source"] == "webull_sandbox_stream"
    book = observed_quote(quote["quotes"][0], stamp)
    assert book is not None and book.reference_price_basis == WEBULL_DEPTH_BASIS
    assert book.last == Decimal("10.0099") and book.asof == stamp
    tick, late = sc._sample("tick", message(stamp), received, SESSION, {"UP": NOW})
    assert late is delayed and tick["trades"][0]["price"] == "10.00"
    assert tick["time"] == received.isoformat() and tick["trades"][0]["asof"] == stamp.isoformat()
    assert sc._sample("quote", message(SESSION.market_close), received, SESSION, {"UP": NOW}) is None


def test_rejects_books_before_decision_future_unknown_crossed_or_without_depth():
    def sample(m, now=NOW):
        return sc._sample("quote", m, now, SESSION, {"UP": NOW})
    assert sample(message(NOW - timedelta(seconds=1))) is None
    assert sample(message(NOW + timedelta(seconds=1))) is None
    assert sample(message(), NOW + timedelta(minutes=21)) is None
    m = message()
    m.basic.symbol = "OUT"
    assert sample(m) is None
    m = message()
    m.bids[0].size = 0
    assert sample(m) is None
    m = message()
    m.bids[0].price = Decimal("11")
    assert sample(m) is None


def test_stream_integration_uses_only_sandbox_and_never_mixes_delayed_records(tmp_path, monkeypatch, caplog):
    class Clock:
        now = staticmethod(lambda _: NOW + timedelta(minutes=16))
    class SandboxStream:
        subscribed = Event()
        closed = Event()
        def connect_and_loop_forever(self, logger_enable):
            assert not logger_enable
            self.on_quotes_subscribe(self, None, None)
            self.closed.wait(6)
        def subscribe(self, symbols, category, fields):
            logging.getLogger("webull.core.client").error("private headers")
            assert symbols == ["UP"] and fields == ["QUOTE", "TICK"] and category == "US_STOCK"
            self.on_subscribe_success(self, None, None)
            self.on_quotes_message(self, "quote", message(Clock.now(None)))
            self.on_quotes_message(self, "quote", message(Clock.now(None)))
            self.on_quotes_message(self, "tick", message(NOW + timedelta(minutes=1)))
            self.subscribed.set()
        def is_connected(self):
            return True
        def disconnect(self):
            self.closed.set()
    stream = SandboxStream()
    monkeypatch.setattr(sc, "datetime", Clock)
    monkeypatch.setattr(sc, "_new_client", lambda config: stream)
    capture = sc.ShadowCapture(tmp_path, WebullSessionConfig())
    capture.observe(NOW, NOW, [], [snapshot("UP", ready=False)], CONFIG)
    try:
        assert stream.subscribed.wait(5)
        delayed = tmp_path / "shadow" / "delayed" / f"{NOW.date()}.jsonl"
        for _ in range(40):
            if delayed.exists() and delayed.stat().st_size:
                break
            Event().wait(.05)
        tick, = rows(delayed)
        assert tick["delayed"] and tick["trades"][0]["symbol"] == "UP"
        roster, book = rows(tmp_path / "shadow" / delayed.name)
        assert roster["watched"] and book["quotes"][0]["symbol"] == "UP"
        assert not book["delayed"] and "private headers" not in caplog.text
    finally:
        capture.close()
        assert stream.closed.wait(2)


def test_storage_budget_and_paper_guard(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        sc.ShadowCapture(tmp_path, SimpleNamespace(sandbox_mode=False, live_mode=True))
    monkeypatch.setattr(sc, "DAY_LIMIT", 50)
    day = sc.CaptureDay(tmp_path, SESSION)
    with pytest.raises(OSError):
        day.roster(NOW, NOW, [], [snapshot("TEST", ready=False)], CONFIG)
    assert not day.path.exists()


def test_reconnect_requires_subscription_and_empty_depth_cannot_block_later_symbols(tmp_path, monkeypatch):
    monkeypatch.setattr(sc, "datetime", SimpleNamespace(now=lambda _: NOW))
    day = sc.CaptureDay(tmp_path, SESSION)
    day.watched["UP"] = NOW
    calls = []
    stream = sc._Stream(None, day, Queue())
    def subscribe(*args):
        calls.append(args[0])
        stream.acknowledged.set()
    stream.client = SimpleNamespace(subscribe=subscribe, is_connected=lambda: True)
    stream.worker = SimpleNamespace(is_alive=lambda: True)
    stream.update()
    stream.next_attempt = 0
    day.watched["DOWN"] = NOW
    stream.update()
    stream.next_attempt = 0
    stream.ready.set()
    stream.update()
    assert calls == [["UP"], ["DOWN"], ["UP", "DOWN"]]
    no_book = message()
    no_book.bids = []
    stream._receive(stream.client, "quote", no_book)
    assert stream.dropped == 1


def test_no_acknowledgement_leaves_the_roster_pending_with_backoff(tmp_path):
    day = sc.CaptureDay(tmp_path, SESSION)
    day.watched["UP"] = NOW
    calls = []
    stream = sc._Stream(None, day, Queue())
    stream.client = SimpleNamespace(subscribe=lambda *a: calls.append(a[0]), is_connected=lambda: True)
    stream.worker = SimpleNamespace(is_alive=lambda: True)
    stream.update()
    stream.update()
    assert calls == [["UP"]] and not stream.subscribed
    assert stream.next_attempt > sc.monotonic()


def test_replay_keeps_source_clock_reconstructions_separate_from_live_books(tmp_path):
    from god_help_tradebot.shadow_replay import replay

    day = sc.CaptureDay(tmp_path, SESSION)
    snapshots = [snapshot("UP", ready=False), snapshot("DOWN", short=True, ready=False)]
    day.roster(NOW, NOW, [], snapshots, CONFIG)
    for source in (NOW + timedelta(seconds=2), NOW + timedelta(seconds=20)):
        for name in ("UP", "DOWN"):
            m = message(source)
            m.basic.symbol = name
            if source.second == 20:
                m.bids[0].price = Decimal("14") if name == "UP" else Decimal("6")
                m.asks[0].price = m.bids[0].price + Decimal("0.01")
            received = source if name == "UP" else source + timedelta(minutes=15)
            row, delayed = sc._sample("quote", m, received, SESSION, day.watched)
            day._write(row, delayed=delayed)
    result = replay(tmp_path, NOW.date(), NOW + timedelta(minutes=20))
    forward = {row["symbol"]: row for row in result["rows"]}
    historical = {row["symbol"]: row for row in result["delayed"]}
    assert forward["UP"]["exit"] == historical["DOWN"]["exit"] == "target"
    assert historical["UP"]["status"] == forward["DOWN"]["status"] == "no_entry_book"
    assert not result["promotion_eligible"]
