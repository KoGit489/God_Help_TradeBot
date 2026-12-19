"""Paper decision comparisons must be causal, observer-only and robust to outages."""
from datetime import timedelta
from decimal import Decimal
import json
from queue import Empty, Queue
from types import SimpleNamespace

import pytest

from god_help_tradebot import alternative_capture as ac
from god_help_tradebot import shadow_capture as sc
from god_help_tradebot.broker import WebullSessionConfig
from god_help_tradebot.monitor import MonitorLoop
from god_help_tradebot.paper import PaperBroker, Quote
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.state import EquityPerformanceStore
from test_shadow_capture import NOW, SESSION, CONFIG, message, rows, snapshot

DAY = NOW.date()
END = SESSION.market_close + timedelta(minutes=21)


def book(symbol, stamp, price=10):
    return sc._book(Quote(symbol, Decimal(price), Decimal(price), Decimal(price),
                          Decimal(70), Decimal(80), asof=stamp))


def decision(start, fallback=False):
    stages = []
    for index, name in enumerate(ac.PHASES, 1):
        at = start + timedelta(seconds=index)
        stages.append(dict(stage=name, symbol="LEAD", time=at.isoformat(), book=book("LEAD", at)))
    contenders = [dict(symbol=symbol, side=side, rank=rank) for rank, (symbol, side) in enumerate(
        [("LEAD", "long"), ("UP", "long"), ("DOWN", "short"), ("LONG", "long"),
         ("SHORT", "short"), ("EXTRA", "short")], 1)]
    return dict(version=1, stages=stages, contenders=contenders,
                entry=dict(symbol="LEAD", side="BUY", fallback=fallback, quantity=100))


def summary(data):
    return ac.report(data / "research", data, END)


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_two_per_direction_on_distinct_books_and_no_outcome_substitution(tmp_path, tier):
    start = NOW if tier == "main" else NOW + timedelta(minutes=16)
    day = sc.CaptureDay(tmp_path, SESSION)
    tape = day.alternatives
    trace = decision(start, tier == "fallback")
    for i in range(1, 4):
        at = start + timedelta(seconds=i)
        # An extra name with complete quotes cannot displace a missing higher rank.
        for symbol in ["UP", "DOWN", "EXTRA"]:
            tape.add(book(symbol, at), at, ac.SOURCES[0])
    # The second direction's REST quote was genuinely observed during rank.
    at = start + timedelta(seconds=.5)
    trace["stages"].insert(0, dict(stage="rank", symbol="SHORT", time=at.isoformat(),
                                   book=book("SHORT", at)))
    # A single quote cannot be replayed three times. Late receipts are inadmissible.
    tape.add(book("LONG", at), at, ac.SOURCES[1])
    tape.add(book("LONG", start+timedelta(seconds=2)), start+timedelta(seconds=4), ac.SOURCES[1])
    tape.record(tmp_path, start+timedelta(seconds=3), trace)
    result = summary(tmp_path)
    assert result["status"] == "audited" and not result["promotion_eligible"]
    for side in ac.SIDES:
        assert result[tier][side] == dict(nominated=2, rank=2, validate=1, submit=1,
                                          paired=1, paired_rechecks_only=0, paired_sessions=1)
    row, = rows(tmp_path / "shadow" / "comparisons" / f"{DAY}.jsonl")
    assert [v["symbol"] for v in row["alternatives"]] == ["UP", "DOWN", "LONG", "SHORT"]
    assert not row["promotion_eligible"] and "quantity" not in row
    assert not (tmp_path / f"{DAY}.jsonl").exists()
    assert not (tmp_path / "research" / "promotion.json").exists()
    assert ac.report(tmp_path, tmp_path, NOW)["status"] == "waiting_for_data"


def test_prepared_opening_rechecks_and_quote_rejection(tmp_path):
    tape = ac.AlternativeTape(SESSION)
    trace = decision(NOW)
    trace["stages"].pop(0)
    for i in (2, 3):
        at = NOW + timedelta(seconds=i)
        tape.add(book("UP", at), at, ac.SOURCES[1])
        tape.add(dict(book("DOWN", at), inferred=True), at, ac.SOURCES[0])
        tape.add(dict(book("DOWN", at), delayed=True), at, ac.SOURCES[0])
        tape.add(book("DOWN", at), at, "simulated")
        tape.add(book("LONG", at), at, ac.SOURCES[0])
        tape.add(book("LONG", at, 11), at, ac.SOURCES[1])  # conflicting same timestamp
        tape.add(book("SHORT", NOW-timedelta(seconds=1)), at, ac.SOURCES[0])
    tape.record(tmp_path, at, trace)
    r = summary(tmp_path)["main"]
    assert r["long"]["paired_rechecks_only"] == 1 and not r["long"]["paired"]
    assert r["long"]["validate"] == 1 and r["short"]["validate"] == 0
    path = tmp_path / "shadow" / "comparisons" / f"{DAY}.jsonl"
    row, = rows(path)
    row["alternatives"][0]["stages"][0]["received"] = END.isoformat()
    path.write_text(json.dumps(row) + "\n")
    assert summary(tmp_path)["invalid_days"] == [str(DAY)]
    assert not summary(tmp_path)["main"]["decisions"]


def test_fast_existing_stream_supports_comparisons_without_extra_file_samples(tmp_path, monkeypatch):
    now = [NOW]
    monkeypatch.setattr(sc, "datetime", SimpleNamespace(now=lambda _: now[0]))
    day = sc.CaptureDay(tmp_path, SESSION)
    day.watched["UP"] = NOW
    stream = sc._Stream(None, day, Queue())
    stream.client = object()
    for i in range(1, 4):
        now[0] = NOW + timedelta(seconds=i)
        stream._receive(stream.client, "quote", message(now[0]))
    assert stream.events.qsize() == 1
    day.alternatives.record(tmp_path, now[0], decision(NOW))
    assert summary(tmp_path)["main"]["long"]["paired"] == 1
    assert not day.path.exists()


def _prepare(tmp_path, monkeypatch):
    capture = sc.ShadowCapture(tmp_path, WebullSessionConfig())
    capture.day = DAY
    monkeypatch.setattr(sc, "datetime", SimpleNamespace(now=lambda _: NOW+timedelta(seconds=5)))
    monkeypatch.setattr(sc._Stream, "update", lambda self: None)
    monkeypatch.setattr(sc, "WRITER_RETRIES", (0, 0, 0))
    return capture


def test_single_writer_recovers_from_transient_failure_and_withholds_compromised_day(tmp_path, monkeypatch, caplog):
    capture = _prepare(tmp_path, monkeypatch)
    day = sc.CaptureDay(tmp_path, SESSION)
    day.roster(NOW, NOW, [], [snapshot("UP", ready=False)], CONFIG)
    day.alternatives.record(tmp_path, NOW+timedelta(seconds=3), decision(NOW))
    assert not ac.impaired(tmp_path, DAY)
    attempts = []
    def update(stream):
        attempts.append(dict(stream.day.watched))
        if len(attempts) == 1:
            raise RuntimeError("private headers")
    monkeypatch.setattr(sc._Stream, "update", update)
    capture.events.put_nowait((NOW, NOW, (), (snapshot("DOWN", True, False),), CONFIG))
    def finish(**kwargs):
        capture.close()
        return capture.events.get_nowait()
    capture._run(SESSION, SimpleNamespace(get=finish))
    assert attempts == [{"UP": NOW}, {"UP": NOW}]
    assert [row["symbol"] for row in rows(day.path)] == ["UP", "DOWN"]
    assert "private headers" not in caplog.text
    assert ac.impaired(tmp_path, DAY)
    markers = rows(ac.gap_path(tmp_path, DAY))
    assert [row["event"] for row in markers] == ["gap", "resumed"]
    assert summary(tmp_path)["impaired_days"] == [DAY.isoformat()]
    assert not summary(tmp_path)["main"]["decisions"]


@pytest.mark.parametrize("error,attempts", [(RuntimeError, 4), (sc._StorageLimit, 1)])
def test_bounded_failures_and_storage_stop(tmp_path, monkeypatch, error, attempts):
    capture = _prepare(tmp_path, monkeypatch)
    calls = []
    def fail(*args):
        calls.append(True)
        raise error("private headers")
    monkeypatch.setattr(sc, "CaptureDay", fail)
    capture._run(SESSION, capture.events)
    assert len(calls) == attempts and capture._halted
    capture.decision(NOW, decision(NOW))
    assert capture.events.empty()
    assert rows(ac.gap_path(tmp_path, DAY))[-1]["event"] == "stopped"
    assert "private headers" not in ac.gap_path(tmp_path, DAY).read_text()


def test_queue_pressure_cannot_block_order_owner_and_marks_gap(tmp_path, monkeypatch):
    capture = _prepare(tmp_path, monkeypatch)
    capture.events = Queue(maxsize=1)
    capture.decision(NOW, decision(NOW))
    capture.decision(NOW, decision(NOW))
    assert capture._dropped == 1 and not ac.impaired(tmp_path, DAY)
    def finish(**kwargs):
        capture.close()
        raise Empty
    capture._run(SESSION, SimpleNamespace(get=finish))
    assert rows(ac.gap_path(tmp_path, DAY))[0]["cause"] == "queue_full"


def test_stalled_writer_does_not_launch_another_writer(tmp_path, monkeypatch, caplog):
    capture = _prepare(tmp_path, monkeypatch)
    capture._beat = sc.monotonic() - 40
    capture.writer = sentinel = object()
    capture.tick(NOW)
    capture.tick(NOW)
    assert capture.writer is sentinel and caplog.text.count("heartbeat overdue") == 1
    def finish(**kwargs):
        capture.close()
        raise Empty
    capture._run(SESSION, SimpleNamespace(get=finish))
    assert [m["event"] for m in rows(ac.gap_path(tmp_path, DAY))] == ["gap", "resumed"]


def test_paper_fallback_handoff_uses_only_books_requested_by_the_order_owner(tmp_path, monkeypatch):
    start = NOW + timedelta(minutes=90)
    capture = _prepare(tmp_path, monkeypatch)
    snapshots = [snapshot("AAA"), snapshot("BBB", True), snapshot("CCC")]
    calls = []
    for enabled in (False, True):
        directory = tmp_path / str(enabled)
        recorder = SessionRecorder(directory)
        if enabled:
            recorder.shadow = capture
        broker = PaperBroker(10000)
        broker.get_buying_power = lambda: broker.cash
        for s in snapshots:
            broker.process_quote(Quote(s.symbol, *[Decimal(10)]*3, Decimal(100), Decimal(100), asof=start))
        used = []
        get_quote = broker.get_latest_quote
        broker.get_latest_quote = lambda s: (used.append(s), get_quote(s))[1]
        loop = MonitorLoop(broker, CONFIG, recorder=recorder, snapshot_provider=lambda: snapshots,
                           now_provider=lambda: start, allow_entries=True, allow_shorts=True,
                           performance_store=EquityPerformanceStore(directory / "ledger.json", "test"))
        poll = loop.run_once()
        assert len(poll.entries) == len(broker.orders) == 1
        calls.append((list(used), poll.entries[0].symbol, poll.entries[0].side))
    assert calls[0] == calls[1]
    def drain(**kwargs):
        if capture.events.empty():
            capture.close()
            raise Empty
        return capture.events.get_nowait()
    capture._run(SESSION, SimpleNamespace(get=drain))
    report = summary(tmp_path)
    assert report["fallback"]["decisions"] == 1
    assert sum(report["fallback"][s]["nominated"] for s in ac.SIDES) == 2
    assert not report["promotion_eligible"]


def test_paired_costs_use_executable_side_and_a_session_vote(tmp_path):
    tape = ac.AlternativeTape(SESSION)
    for i in (1, 2, 3):
        stamp = NOW + timedelta(seconds=i)
        for name, last in (("UP", 11), ("DOWN", 9)):
            tape.add(book(name, stamp, last if i == 3 else 10), stamp, ac.SOURCES[0])
    tape.record(tmp_path, stamp, decision(NOW))
    result = summary(tmp_path)["execution"]
    for side, dollars in (("long", 11 * 80), ("short", 9 * 70)):
        assert result["main"][side] == dict(sessions=1, median_adverse_move_bps=1000,
                                            median_submit_spread_bps=0, median_visible_entry_dollars=dollars)
        assert result["fallback"][side]["median_adverse_move_bps"] is None
