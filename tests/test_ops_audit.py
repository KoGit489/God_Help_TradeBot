"""Order handling keeps priority over research, even under partial outages."""
from datetime import timedelta
from types import SimpleNamespace
import subprocess
import time

import pytest

from god_help_tradebot import shadow_worker
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import PaperBroker
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.research import ResearchWorker
from god_help_tradebot.state import EquityPerformanceStore
from test_ranking_books import fixture, STREAM, book, SESSION


@pytest.mark.parametrize("damage", ["none", "stale", "conflict", "future", "source", "name", "busy", "repeat"])
def test_priority_sampling_cannot_call_broker_or_invent_depth(tmp_path, damage):
    when, _, tape = fixture()
    recorder = SessionRecorder(tmp_path)
    recorder.shadow = SimpleNamespace(execution_tape=tape)
    recorder.watched = {"UP": None}
    recorder._watch_day = when.date()
    history = tape.recent["UP"]
    if damage == "stale":
        when += timedelta(seconds=13)
    elif damage == "conflict":
        tape.add(book("UP", when, 15), when, STREAM)
    elif damage == "future":
        when -= timedelta(seconds=2)
    elif damage in ("source", "name"):
        for index, (stamp, received, _, raw) in enumerate(history):
            if damage == "name":
                raw["symbol"] = "OTHER"
            else:
                history[index] = (stamp, received, "other", raw)
    elif damage == "busy":
        tape.lock.acquire()
    elif damage == "repeat":
        recorder._last_book["UP"] = when
        when += timedelta(seconds=10)
    try:
        recorder.follow_candidates(object(), when, stream_only=True)
    finally:
        if damage == "busy":
            tape.lock.release()
    assert recorder._path_for(when).exists() == (damage == "none")
    if damage == "none":
        assert recorder._last_book == {"UP": when}


def test_ignore_unrelated_depth(tmp_path):
    from god_help_tradebot.execution_evidence import observed_quote
    when, _, _ = fixture()
    recorder = SessionRecorder(tmp_path)
    recorder.watched = {"UP": None}
    recorder._watch_day = when.date()
    broker = SimpleNamespace(get_execution_quote=lambda _: observed_quote(book("DOWN", when), when))
    recorder.follow_candidates(broker, when)
    assert not recorder._last_book


@pytest.mark.parametrize("offset,refresh", [(-60, False), (0, False), (600, True), (-120, False), (-2, False)])
def test_exchange_news_lookup_stays_out_of_critical_execution(tmp_path, monkeypatch, offset, refresh):
    origin = SESSION.market_close if offset in (-120, -2) else SESSION.market_open
    when = origin + timedelta(seconds=offset)
    loop = MonitorLoop(PaperBroker(10000), regular_session_strategy(BotConfig()), now_provider=lambda: when,
                       performance_store=EquityPerformanceStore(tmp_path/"ledger.json", "test"), allow_entries=False)
    calls = []
    monkeypatch.setattr(loop, "_maybe_refresh_exchange_calendar", lambda summary: calls.append(when))
    loop._run_cycle(LoopSummary())
    assert bool(calls) is refresh


@pytest.mark.parametrize("kind,limit", [("research", 3600), ("live", 600), ("download", 600)])
def test_worker_timeout_reaps_before_relaunch_and_failed_spawn_retries(tmp_path, monkeypatch, kind, limit):
    clock = [0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(shadow_worker, "monotonic", lambda: clock[0])
    events = []
    children = []

    def start(*args, **kwargs):
        if not events:
            events.append("failed")
            raise OSError("temporary unavailable")
        child = SimpleNamespace(returncode=None, terminate=lambda: events.append("term"),
                                kill=lambda: events.append("kill"))
        child.poll = lambda: child.returncode
        children.append(child)
        events.append("start")
        return child

    monkeypatch.setattr(subprocess, "Popen", start)
    root, data = tmp_path/"research", tmp_path/"data"
    if kind == "research":
        worker = ResearchWorker(root, data)
        tick = lambda: worker.tick(BotConfig())
    else:
        worker = shadow_worker.ShadowWorker(root, data)
        when = SESSION.market_open if kind == "live" else SESSION.market_close + timedelta(hours=1)
        (data/"shadow").mkdir(parents=True)
        (data/"shadow"/f"{when.date()}.jsonl").touch()
        tick = lambda: worker.tick(when + timedelta(seconds=clock[0]))
    with pytest.raises(OSError):
        tick()
    clock[0] = 1
    tick()
    assert events == ["failed"]
    clock[0] = 60
    tick()
    assert events == ["failed", "start"]
    clock[0] += limit
    tick()
    clock[0] += 1
    tick()
    assert events[-1] == "term"
    clock[0] += 15
    tick()
    assert events == ["failed", "start", "term", "kill"]
    children[0].returncode = -9
    clock[0] += 20
    tick()
    if kind == "download":
        assert len(children) == 1
        clock[0] = 3660
        tick()
    assert len(children) == 2
    clock[0] += 30
    tick()
    assert events == ["failed", "start", "term", "kill", "start"]


def test_closing_sample_survives_end_of_high_frequency_collection(tmp_path, monkeypatch):
    from queue import Queue
    from god_help_tradebot import shadow_capture as sc
    from test_shadow_capture import message

    when = SESSION.market_close - timedelta(seconds=33)
    monkeypatch.setattr(sc, "datetime", SimpleNamespace(now=lambda _: when))
    day = sc.CaptureDay(tmp_path, SESSION)
    day.watched["UP"] = SESSION.market_open
    assert when > day.fast_until
    stream = sc._Stream(None, day, Queue())
    stream.client = object()
    stream._receive(stream.client, "quote", message(when))
    assert not stream.fast_quotes and stream.events.qsize() == 1
    recorder = SessionRecorder(tmp_path)
    recorder.shadow = SimpleNamespace(execution_tape=day.alternatives)
    recorder.watched = {"UP": None}
    recorder._watch_day = when.date()
    recorder.follow_candidates(object(), when, stream_only=True)
    assert recorder._last_book == {"UP": when}
