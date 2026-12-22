"""Instrumented, paper-only observations. No connection to a broker or live clock."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import inspect
import os
from queue import Queue
from types import SimpleNamespace

import pytest
import recorded_days as rd
from test_adaptive_coverage import DAY, SESSION, MAIN, FALL, _frame, _primary, _recover
from test_autoscreen import _broker, _row
from test_ranking_runtime import fallbacks, opening
from test_shadow_capture import CONFIG, message
from god_help_tradebot import adaptive_capture as ac, adaptive_coverage as coverage, capture_audit as audit
from god_help_tradebot import autoscreen, market_context, shadow_capture as base
from god_help_tradebot.borrow_evidence import SOURCE
from god_help_tradebot.broker import WebullSessionConfig
from god_help_tradebot.recorder import SessionRecorder


def test_subscription_adapter_tracks_original_writer_protocol():
    # The base writer is a locked prospective method and cannot be refactored
    # just to add a callback. Require review of every future protocol change.
    def code(fn):
        return [line.strip() for line in inspect.getsource(fn).splitlines()
                if line.strip() and not line.strip().startswith("#")]
    before, after = code(base.ShadowCapture._run), code(ac.ShadowCapture._run)
    assert before == [line.replace("self._stream = _ObserverStream(self.config, day, events, self)",
                                   "_Stream(self.config, day, events)") for line in after]


def test_screener_attribution_survives_duplicate_lists_and_snapshot_copy():
    broker = _broker([_row("ABC", 10., .02, 200000, 3, 9, 11)], {})
    result = autoscreen.discover_market_snapshots(broker, CONFIG, allow_shorts=True, allow_price_fallback=True)
    candidate, = result.snapshots
    sources = SessionRecorder._snapshot_to_dict(candidate)["discovery_sources"]
    assert len(sources) == len(set(sources))
    assert {s.split(":")[0] for s in sources} == {"most_active", "gainers", "losers"}
    assert candidate == replace(candidate, discovery_sources=())


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_real_callback_keeps_transient_crossing_between_ticks(tmp_path, monkeypatch, tier, side):
    at = FALL if tier == "fallback" else MAIN
    tick = at + timedelta(seconds=17 if tier == "main" else 1)
    clock = SimpleNamespace(now=lambda _: tick)
    monkeypatch.setattr(ac, "datetime", clock)
    monkeypatch.setattr(base, "datetime", clock)
    if tier == "main":
        p = next(iter(opening(side).values()))
        s = replace(p.candidate.snapshot, **rd.reach_fields(DAY), discovery_sources=("losers:MIN_5",))
        pick = replace(p, candidate=replace(p.candidate, snapshot=s))
    else:
        p = fallbacks(side)[0]
        pick = replace(p, snapshot=replace(p.snapshot, discovery_sources=("losers:MIN_5",)))
    journal = ac.Journal(tmp_path, SESSION)
    journal.nominate(at, at, tier, [pick], None)
    observer = ac.ShadowCapture(tmp_path, WebullSessionConfig())
    observer._channels["AA"] = Queue(maxsize=10)
    day = ac.CaptureDay(tmp_path, SESSION)
    day.watched["AA"] = at
    day.fast_until = at
    stream = ac._ObserverStream(None, day, Queue(), observer)
    stream.client = object()
    stream.subscribed.add("AA")
    journal.verify(stream, None, tick)
    if side == "short":
        rd.write_lines(tmp_path, DAY, [dict(time=tick.isoformat(), borrow={
            "AA": dict(shortable=True, asof=tick.isoformat(), permitted_quantity=24, source="dated_locate")
        })])
    for price in (10, 14 if side == "long" else 6, 10):
        msg = message(tick)
        msg.basic.symbol = "AA"
        msg.bids[0].price, msg.asks[0].price = Decimal(price), Decimal(price) + Decimal(".01")
        stream._receive(stream.client, "quote", msg)
        journal.drain(observer._channels, observer._overflow, tick)
        tick += timedelta(seconds=1)
    assert stream.events.qsize() == 1
    result = _recover(tmp_path, tier)
    assert result["status"] == "audited"
    assert [r["outcome"] for r in result["rows"]] == ["target"]
    report = result["coverage"]["audit"]
    candidate, = report["candidates"]
    assert candidate["first_stream_seconds"] == candidate["first_book_seconds"] == (17 if tier == "main" else 1)
    assert candidate["subscription"] == "delivered" and candidate["barrier_events"] == 1
    assert report["by_source"]["losers:MIN_5"]["targets"] == 1
    if side == "short":
        assert report["borrow"]["AA"][0]["permitted_quantity"] == 24
    assert ac.Journal(tmp_path, SESSION).trials["AA"][0].row["exit"] == "target"
    observer.close()


def test_stop_on_trade_latches_until_next_executable_quote(tmp_path):
    j = ac.Journal(tmp_path, SESSION)
    j.nominate(FALL, FALL, "fallback", [fallbacks("long")[0]], None)
    stop = FALL + timedelta(seconds=2)
    j.sample(dict(_frame(FALL, "AA"), source=ac.SOURCES[0]))
    j.sample(dict(time=stop.isoformat(), trades=[dict(symbol="AA", asof=stop.isoformat(), price="9", volume=2)],
                  source=ac.SOURCES[0]))
    assert not _recover(tmp_path)["rows"]
    j.sample(dict(_frame(stop + timedelta(seconds=1), "AA", 11), source=ac.SOURCES[0]))
    result, = _recover(tmp_path)["rows"]
    assert result["outcome"] == "stop"


def test_a_stream_ack_alone_is_never_delivery(tmp_path):
    journal = ac.Journal(tmp_path, SESSION)
    journal.nominate(FALL, FALL, "fallback", fallbacks("long"), None)
    journal.append(event="subscription", time=FALL.isoformat(), watched=["AA", "BB"], acknowledged=["AA"])
    journal.sample(dict(_frame(FALL, "AA"), source=ac.SOURCES[1]))
    result = _recover(tmp_path)["coverage"]["audit"]["candidates"]
    assert [r["subscription"] for r in result] == ["ack_only", "unconfirmed", "unknown"]
    assert result[0]["first_book_seconds"] == 0 and result[0]["first_stream_seconds"] is None


@pytest.mark.parametrize("kind", ["halted", "volatility_pauses", "provider_gaps", "recorder_gap"])
def test_local_drops_and_market_interruptions_never_spread_between_names(tmp_path, kind):
    journal = ac.Journal(tmp_path, SESSION)
    journal.nominate(FALL, FALL, "fallback", fallbacks("long"), None)
    two = FALL + timedelta(seconds=2)
    frames = [_frame(FALL, "AA"), _frame(two, "AA", 11)]
    for row, price, stamp in zip(frames, (10, 11), (FALL, two)):
        row["quotes"].append(rd.quote_row("BB", price, stamp))
    if kind == "recorder_gap":
        journal.drain({}, {"AA": two}, two)
    else:
        frames[0][kind] = ["AA"]
    rd.write_lines(tmp_path, DAY, frames)
    result = _recover(tmp_path)
    assert [r["symbol"] for r in result["rows"]] == ["BB"]
    assert result["coverage"]["counts"][kind] == 1


def test_only_independent_gap_can_be_scoped(tmp_path):
    data, symbol, start = _primary(tmp_path)
    rd.write_lines(data, DAY, [_frame(start, symbol), _frame(start + timedelta(seconds=5), symbol, 11)])
    ac.boundary(data, SESSION, "gap", start, "comparison")
    assert _recover(data)["rows"] and not _recover(data)["promotion_eligible"]
    ac.boundary(data, SESSION, "gap", start, "queue_full")
    assert _recover(data)["status"] == "impaired"


def test_borrow_timeline_preserves_observed_quantity_and_denial_no_late_authority(tmp_path):
    data, symbol, start = _primary(tmp_path, short=True)
    later = start + timedelta(seconds=1)
    frames = [_frame(start, symbol, short_request=dict(symbol=symbol, quantity=80, token="private")),
              _frame(later, symbol, 9, short_fill=dict(symbol=symbol, quantity=20, token="private")),
              dict(time=later.isoformat(), borrow={symbol: dict(asof=later.isoformat(), shortable=False,
                                                               source="webull_sandbox_borrow_denial")})]
    rd.write_lines(data, DAY, frames)
    report = _recover(data)
    assert not report["rows"]
    timeline = report["coverage"]["audit"]["borrow"][symbol]
    assert [r["status"] for r in timeline] == ["requested", "filled", "denied"]
    assert timeline[1]["filled_quantity"] == 20 and "private" not in str(timeline)


def test_rechecking_without_supplement_does_not_depend_on_bad_sidecar(tmp_path):
    data, symbol, start = _primary(tmp_path)
    rd.write_lines(data, DAY, [_frame(start, symbol), _frame(start + timedelta(seconds=5), symbol, 11)])
    rd.write_lines(data/"supplemental", DAY, [dict(invalid="missing authority")])
    assert _recover(data)["status"] == "invalid"
    assert coverage.recover(data, str(DAY), "fallback", include_supplemental=False)["rows"]


def test_writer_retries_transient_failure_with_same_nominations(tmp_path, monkeypatch):
    observer = ac.ShadowCapture(tmp_path, WebullSessionConfig())
    monkeypatch.setattr(ac, "datetime", SimpleNamespace(now=lambda _: FALL))
    monkeypatch.setattr(ac, "RETRY", (0, 0))
    original, attempts = ac.Journal.append, []
    def flaky(self, **row):
        attempts.append(row["event"])
        if len(attempts) == 1:
            raise OSError("offline")
        original(self, **row)
        if row["event"] == "coverage":
            observer.stop.set()
    monkeypatch.setattr(ac.Journal, "append", flaky)
    observer._expansion.put_nowait((FALL, FALL, "fallback", fallbacks("long"), None))
    observer._collect()
    assert attempts[:2] == ["nomination", "nomination"]
    assert observer._failed is None
    assert len(ac.Journal(tmp_path, SESSION).lanes["fallback", "long"]) == 3


def test_terminal_writer_failure_keeps_independent_dated_boundary(tmp_path, monkeypatch):
    observer = ac.ShadowCapture(tmp_path, WebullSessionConfig())
    now = FALL + timedelta(seconds=35)
    monkeypatch.setattr(ac, "datetime", SimpleNamespace(now=lambda _: now))
    journal = ac.Journal(tmp_path, SESSION)
    journal.nominate(FALL, FALL, "fallback", fallbacks("long"), None)
    def interrupted(*args, **kwargs):
        observer.stop.set()
        raise PermissionError("unavailable")
    monkeypatch.setattr(ac.Journal, "append", interrupted)
    observer._expansion.put_nowait((FALL, FALL, "fallback", fallbacks("long"), None))
    observer._collect()
    assert observer._failed == DAY
    assert (tmp_path/"learning"/"health"/f"{DAY}.jsonl").is_file()
    frames = [_frame(FALL, "AA"), _frame(FALL + timedelta(seconds=3), "AA", 11),
              _frame(FALL, "BB"), _frame(FALL + timedelta(seconds=9), "BB", 11)]
    rd.write_lines(tmp_path, DAY, frames)
    result = _recover(tmp_path)
    assert [r["symbol"] for r in result["rows"]] == ["AA"]
    assert result["coverage"]["counts"]["recorder_gap"] == 2  # BB and CC were still unresolved.
    marker = tmp_path/"learning"/"health"/f"{DAY}.jsonl"
    marker.write_bytes(marker.read_bytes() + b"{")
    assert not _recover(tmp_path)["rows"]


def test_390_minute_journal_budget_including_maximum_scan_and_32_active_names(tmp_path):
    from god_help_tradebot.alternative_capture import AlternativeTape
    journal = ac.Journal(tmp_path, SESSION)
    def count_bytes(**row):
        journal.size += len(journal._encode(row))
    journal.append = count_bytes
    sample = fallbacks("long")[0].snapshot
    roster = [replace(sample, symbol=f"TEST{i}", change_percent=13.12345, price=10.0245)
              for i in range(market_context.MAX_SCAN)]
    def nominate(tier, when):
        history = []
        for i in reversed(range(9)):
            history.append(market_context.build(roster, when - timedelta(seconds=i*20), previous=history))
        picks = []
        for side in ac.SIDES:
            for n in range(ac.PER_SIDE):
                symbol = f"{tier[0]}{side[0]}{n}".upper()
                if tier == "main":
                    p = next(iter(opening(side).values()))
                    s = replace(p.candidate.snapshot, symbol=symbol, **rd.reach_fields(DAY))
                    picks.append(replace(p, candidate=replace(p.candidate, snapshot=s)))
                else:
                    p = fallbacks(side)[0]
                    picks.append(replace(p, snapshot=replace(p.snapshot, symbol=symbol)))
        journal.nominate(when, when, tier, picks, history[-1])

    def latest(now, names):
        return {s: dict(symbol=s, status="OC", shortable=True, easy_to_borrow=True, source=SOURCE,
                        asof=now.isoformat(), available_at=now.isoformat(),
                        expires_at=(now+timedelta(seconds=60)).isoformat()) for s in names}

    now = MAIN
    nominate("main", now)
    tape = AlternativeTape(SESSION)
    while now < SESSION.market_close:
        if now == FALL:
            nominate("fallback", now)
        for name in journal.trials:
            if journal.book_bytes[name] < ac.BOOK_BYTES:
                journal.missing[name] = 1
                tape.add(rd.quote_row(name, 10., now), now, ac.SOURCES[0])
        journal.verify(None, SimpleNamespace(latest=latest), now)
        journal.tick(tape, now, {})
        now += timedelta(seconds=20)
    assert len(journal.trials) == 32 and min(journal.book_bytes.values()) >= ac.BOOK_BYTES
    assert journal.size < ac.LIMIT * .9


def test_archive_preserves_raw_evidence_and_detects_changes(tmp_path):
    j = ac.Journal(tmp_path, SESSION)
    j.nominate(FALL, FALL, "fallback", fallbacks("long"), None)
    before = j.path.read_bytes()
    tomorrow = FALL + timedelta(days=1)
    assert not audit.archive(tmp_path, FALL)["created"]
    assert audit.archive(tmp_path, tomorrow)["created"] == 1
    assert audit.archive(tmp_path, tomorrow)["verified"] == 1
    assert before == j.path.read_bytes()
    dest, = (j.path.parent/"archive").glob("*/*.json")
    original = dest.read_bytes()
    j.path.write_bytes(before + b"{}\n")
    assert audit.archive(tmp_path, tomorrow)["status"] == "invalid"
    assert dest.read_bytes() == original


def test_health_detects_independent_writer_and_journal_stalls(tmp_path):
    assert audit.health(tmp_path, MAIN)["status"] == "idle"
    assert set(audit.health(tmp_path, FALL)["issues"]) >= {"journal_missing", "writer_missing"}
    j = ac.Journal(tmp_path, SESSION)
    j.nominate(FALL, FALL, "fallback", fallbacks("long"), None)
    os.utime(j.path, (FALL.timestamp(), FALL.timestamp()))
    audit.heartbeat(tmp_path, FALL, "ok")
    assert audit.health(tmp_path, FALL)["status"] == "ok"
    later = FALL + timedelta(minutes=2)
    assert set(audit.health(tmp_path, later)["issues"]) >= {"writer_stalled", "journal_stalled"}
    audit.heartbeat(tmp_path, later, "stopped")
    assert "writer_stopped" in audit.health(tmp_path, later)["issues"]
