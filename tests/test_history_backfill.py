import gzip
import json
from collections import Counter
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import recorded_days as rd
from test_audit_reach import _archive

from god_help_tradebot import history_backfill as bulk, main_research
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.execution_lab import run_execution_lab
from god_help_tradebot.historical_study import collection, refresh, summary
from god_help_tradebot.recorded_history import RecordedStore
from god_help_tradebot.research import ResearchPipeline, read_json, write_json
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.selection_signals import SelectionArchive, completed_backfill

NOW = datetime(2026, 12, 7, 19, tzinfo=EASTERN)
DAY = NOW.date()


def roster(*symbols):
    return [{"symbol": name, "first_seen": "2026-12-01", "source": "scan",
             "side": "short" if index % 2 else "long"} for index, name in enumerate(symbols)]


def row(when, price=10):
    return dict(time=when.isoformat(), open=price, high=price, low=price, close=price, volume=10)


def response(*series, status=200):
    return SimpleNamespace(status_code=status, json=lambda: {"result": [
        {"symbol": symbol, "result": rows} for symbol, rows in series]})


def feed(root, *names, days=12):
    # Convert regular, uncompressed archives to actual SDK-shaped input, newest row first.
    source = root.parent / "fixtures"
    source.mkdir(parents=True, exist_ok=True)
    series = []
    for symbol in names:
        _archive(source, symbol, DAY, previous_close=11 if symbol == "DOWN" else 9)
        rows = read_json(source / f"{symbol}-M5" / "page.json")["bars"]
        rows[-79]["close"] = 10 if symbol == "DOWN" else 13
        if symbol == "DOWN":
            rows[-78].update(high=10, low=7)
        series.append((symbol, rows[::-1]))
    batch = bulk.HistoricalBatch(root, lambda *a, **kw: response(*series))
    batch.prepare(roster(*names), NOW, days=days)
    assert batch.tick(NOW) == "finished"
    return batch


def test_windows_cover_completed_sessions_only_and_respect_half_day():
    now = datetime(2026, 11, 27, 13, 30, tzinfo=EASTERN)
    periods = bulk.windows(now, 180)
    assert datetime.fromtimestamp(periods[0][1], EASTERN) == now.replace(minute=0)
    assert all(newer[0] > older[1] for newer, older in zip(periods, periods[1:]))
    from god_help_tradebot.schedule import get_trading_session
    expected = {day for i in range(180) if get_trading_session(day := now.date() - timedelta(days=i))}
    actual = Counter()
    for start, end in periods:
        group = {day for day in expected if start < get_trading_session(day).market_close.timestamp() <= end}
        assert 0 < len(group) <= 8
        actual.update(group)
    assert actual == Counter(expected)
    assert not bulk.off_hours(now.replace(minute=29))
    assert not bulk.off_hours(now.replace(hour=8))
    assert bulk.off_hours(now) and bulk.off_hours(now.replace(hour=8, minute=29))


def test_pages_are_bounded_named_and_resumable(tmp_path):
    calls = []
    def get(symbols, category, span, **opts):
        calls.append((symbols, opts))
        assert len(symbols) <= 20 and category == "US_STOCK" and span == "M5"
        assert opts["count"] == 1200 and opts["real_time_required"] is False
        assert opts["trading_sessions"] == ["PRE", "RTH"]
        end = datetime.fromtimestamp(opts["end_time"] / 1000, EASTERN)
        return response(*[(s, [row(end), row(end - timedelta(minutes=5), i+1),
                               row(end - timedelta(days=40))]) for i, s in reversed(list(enumerate(symbols)))])
    job = bulk.HistoricalBatch(tmp_path, get)
    names = [f"SYM{i}" for i in range(21)]
    job.prepare(roster(*names), NOW, days=1)
    assert job.tick(NOW.replace(hour=9)) == "trading_hours" and not calls
    assert job.tick(NOW) == "collecting" and completed_backfill(tmp_path) is None
    restored = bulk.HistoricalBatch(tmp_path, get)
    assert restored.tick(NOW + timedelta(seconds=1)) == "cooldown"
    assert restored.tick(NOW + timedelta(seconds=4)) == "finished"
    assert restored.tick(NOW + timedelta(minutes=1)) == "finished"
    assert len(calls) == 2 and calls[1][0] == ["SYM20"]
    assert read_json(job.path)["bars"] == 21
    assert completed_backfill(tmp_path) == job.pages
    times, values = SelectionArchive(tmp_path / "bars", backfill=job.pages)._load("SYM15")
    assert list(times) == [NOW.replace(hour=15, minute=55).timestamp()]
    assert list(values) == [16, 16, 16, 16, 10]


def test_bad_provider_id_cannot_poison_or_remove_unrelated_tickers(tmp_path):
    error = RuntimeError("HTTP Status: 417, Code: INVALID_SYMBOL")
    error.error_code = "INVALID_SYMBOL"
    error.error_msg = "Symbols do not exist in category. [BAD, UNREQUESTED]."
    def invalid(*a, **kw):
        raise error
    job = bulk.HistoricalBatch(tmp_path, invalid)
    job.prepare(roster("OK", "BAD", "A"), NOW, days=30)
    assert job.tick(NOW) == "collecting"
    state = read_json(job.path)
    assert set(state["failures"]) == {"BAD"}
    assert all(names == ["OK", "A"] for _, _, names in state["jobs"])
    job.get_bars = lambda *args, **kwargs: response(("OK", []), ("OK", []))
    assert job.tick(NOW + timedelta(seconds=5)) == "retry"
    assert not job.pages.exists()


@pytest.mark.parametrize("code,expected", [(403, "permission_blocked"), (429, "rate_limited"), (503, "retry")])
def test_service_errors_preserve_cursor_and_limit_request_rate(tmp_path, code, expected):
    job = bulk.HistoricalBatch(tmp_path, lambda *a, **kw: response(status=code))
    job.prepare(roster("A"), NOW, days=1)
    assert job.tick(NOW) == expected
    assert job.tick(NOW + timedelta(seconds=15)) in ("cooldown", "permission_blocked")
    state = read_json(job.path)
    assert state["attempts"] == len(state["jobs"]) == 1 and not state["pages"]


def test_disk_reserve_prevents_request_before_any_page_is_created(tmp_path, monkeypatch):
    job = bulk.HistoricalBatch(tmp_path, lambda *a, **kw: pytest.fail("no disk space"))
    job.prepare(roster("A"), NOW, days=1)
    monkeypatch.setattr(bulk.shutil, "disk_usage", lambda _: SimpleNamespace(free=1))
    assert job.tick(NOW) == "storage_blocked"
    assert len(read_json(job.path)["jobs"]) == 1


def test_later_five_session_windows_use_the_frozen_roster_without_overlap(tmp_path):
    root = tmp_path / "webull"
    feed(root, "UP", "DOWN")
    calls = []
    def get(symbols, category, span, **kwargs):
        end = datetime.fromtimestamp(kwargs["end_time"]/1000, EASTERN)
        calls.append((symbols, end))
        bars = []
        for i in range(7):
            day = end - timedelta(days=i)
            if day.weekday() < 5:
                for j in range(78):
                    stamp = day.replace(hour=9, minute=30) + timedelta(minutes=5*j)
                    bars.append(row(stamp, 10 if j < 77 else 9))
        return response(("UP", bars), ("DOWN", []))

    assert bulk.track_roster(root, NOW + timedelta(days=4), get) is None
    boundary = NOW + timedelta(days=7)
    assert bulk.track_roster(root, boundary.replace(hour=12), get) is None
    assert bulk.track_roster(root, boundary, get)["status"] == "finished"
    assert bulk.track_roster(root, boundary + timedelta(minutes=2), get) is None
    assert calls == [(["UP", "DOWN"], boundary.replace(hour=16))]
    study = refresh(root)
    assert study["frozen_date"] == DAY.isoformat()
    # First subsequent session is flat against the fixture's $10 prior close.
    assert study["fixed_roster_followup"]["long"]["baseline"]["symbol_days"] == 4
    assert study["fixed_roster_followup"]["short"]["gated"]["target_rate"] is None
    assert read_json(root / "tracking" / "backfill.json")["days"] == 5
    assert len(list((root / "backfill-bars").glob("*/*.gz"))) == 2
    assert bulk.track_roster(root, boundary + timedelta(days=7), get)["status"] == "finished"
    assert read_json(root / "tracking" / "backfill.json")["days"] == 10
    assert len(list((root / "tracking" / "backfill-bars").glob("*/*.gz"))) == 2
    # Christmas is a market holiday, so only four sessions have closed on the 28th.
    assert bulk.track_roster(root, boundary + timedelta(days=14), get) is None
    write_json(root / "backfill-roster.json", roster("DOWN", "OTHER"))
    with pytest.raises(ValueError, match="roster changed"):
        bulk.track_roster(root, boundary + timedelta(days=15), get)


def test_validation_waits_for_the_last_tracking_batch_and_preserves_prior_cutoff_on_retry(tmp_path, monkeypatch):
    root = tmp_path / "webull"
    feed(root, "UP", "DOWN")
    path = root / "tracking" / "backfill.json"
    assert main_research.build(root)["opening_comparison"]["tracked_through"] is None
    monkeypatch.setattr(bulk, "BATCH", 1)
    first = NOW + timedelta(days=7)
    second = NOW + timedelta(days=14)
    def get(names, *args, **kwargs):
        end = datetime.fromtimestamp(kwargs["end_time"]/1000, EASTERN)
        return response(("UP", [row(end - timedelta(minutes=5))])) if names == ["UP"] else response()

    assert bulk.track_roster(root, first, get)["status"] == "collecting"
    pending = collection(root)["followup"]
    assert pending["through"] == "2026-12-14" and pending["remaining"] == 1
    assert pending["tracked_through"] is None
    assert main_research.build(root)["reason"] == "collecting"
    assert bulk.track_roster(root, first + timedelta(seconds=5), get)["status"] == "finished_with_gaps"
    state = read_json(path)
    assert state.pop("completed_through") == "2026-12-14"
    assert main_research.build(root)["opening_comparison"]["tracked_through"] == "2026-12-14"

    # A pre-upgrade completed manifest also works and keeps its cutoff through the next request failure.
    write_json(path, state)
    assert collection(root)["followup"]["tracked_through"] == "2026-12-14"
    assert bulk.track_roster(root, second, lambda *a, **k: response(status=503))["status"] == "retry"
    retry = read_json(path)
    assert retry["through"] == "2026-12-21" and retry["completed_through"] == "2026-12-14"
    assert main_research.build(root)["reason"] == "collecting"
    assert bulk.track_roster(root, second + timedelta(seconds=31), get)["status"] == "collecting"
    assert bulk.track_roster(root, second + timedelta(seconds=36), get)["status"] == "finished_with_gaps"
    assert main_research.build(root)["opening_comparison"]["tracked_through"] == "2026-12-21"


@pytest.mark.parametrize("fields", [{}, {"jobs": [[1, 2, ["UP"]]]},
                                    {"jobs": [], "completed_through": "2026-12-07"}])
def test_inconsistent_tracking_completion_cannot_publish_comparison(tmp_path, fields):
    root = tmp_path / "webull"
    feed(root, "UP", "DOWN")
    write_json(root / "tracking" / "backfill.json",
               dict(status="finished", through="2026-12-14", pages=0, bytes=0, **fields))
    assert collection(root)["followup"]["tracked_through"] is None
    assert main_research.build(root)["reason"] == "inconsistent_archive"
    assert refresh(root)["status"] == "incomplete_pages"


def test_primary_forward_shortlist_keeps_priority_and_follow_up_uses_shared_cooldown(tmp_path, monkeypatch):
    from god_help_tradebot.webull_history import WebullHistoryResearch
    batch = feed(tmp_path, "UP", "DOWN")
    now = NOW + timedelta(days=7)
    loop = SimpleNamespace(config=regular_session_strategy(BotConfig()), _now=lambda: now, performance_store=None,
                           exit_plans={}, _pending_limit={}, _pending_exits={}, _rate_limit_backoff_active=False,
                           _consecutive_errors=0, _discovery_window=None, _discovery_cache=[])
    calls = []
    history = WebullHistoryResearch(tmp_path, lambda symbols, *a, **kw: calls.append(symbols) or response(status=429))
    history.seeded_at = now
    history.minute.state_path.write_text('{"symbols":{}}')
    monkeypatch.setattr(history, "_forward_tick", lambda *a: {"status": "shortlist"})
    assert history.tick(loop)["status"] == "shortlist" and not calls
    monkeypatch.setattr(history, "_forward_tick", lambda *a: None)
    assert history.tick(loop)["status"] == "rate_limited"
    assert history.tick(loop)["status"] == "cooldown"
    assert len(calls) == 1 and read_json(batch.path)["status"] == "finished"


def test_refuses_wrong_nested_identity_and_conflicting_prints(tmp_path):
    bar = row(NOW.replace(hour=11))
    job = bulk.HistoricalBatch(tmp_path, lambda *a, **kw: response(
        ("ABC", [dict(bar, symbol="OTHER")]), ("DEF", [bar, dict(bar, volume=3)])))
    job.prepare(roster("ABC", "DEF", "NO"), NOW, days=1)
    assert job.tick(NOW) == "finished_with_gaps"
    assert read_json(job.path)["failures"] == {
        "ABC": {"invalid_series": 1}, "DEF": {"invalid_series": 1}, "NO": {"missing_series": 1}}
    assert not job.pages.exists()


def test_backfill_cache_tracks_coverage_without_making_up_execution_labels(tmp_path):
    root = tmp_path / "research"
    webull = root / "webull"
    job = feed(webull, "UP", "DOWN")
    (webull / "bars").mkdir()
    _archive(webull / "bars", "BASE", DAY)
    assert refresh(webull, seconds=0)["status"] == "processing"
    result = refresh(webull)
    assert result["covered"] == 3 and result["status"] == "measured"
    assert result["combined"]["long"]["gated"]["targets"] == 2
    for side in ("long", "short"):
        study = result["new_tickers"][side]
        assert study["gated"]["targets"] == 1
        assert study["after_first_seen"]["gated"] == study["gated"]
        assert study["premarket_continuation"]["aligned"]["targets"] == 1
    assert refresh(webull)["recomputed"] == 0
    config = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(root, tmp_path / "data")
    pipeline.initialize(config)
    pipeline.run(NOW)
    run_execution_lab(root, tmp_path / "data", config, NOW, lambda *a: None, budget_seconds=10, starting_cash=10000)
    execution = read_json(root / "report.json")
    lab = read_json(root / "strategy-lab.json")
    assert execution["historical_prices"] == lab["historical_prices"] == summary(webull)
    assert execution["recorded"]["eligible_days"] == lab["inventory"]["eligible_days"] == 0
    assert not lab["published"] and not (root / "promotion.json").exists()
    assert not execution["historical_prices"]["promotion_eligible"]
    assert "historical_prices" not in read_json(root / "state.json")
    path = next(job.pages.glob("UP-M5/*.gz"))
    path.write_bytes(gzip.compress(b"x" * 300000))
    assert refresh(webull)["status"] == "incomplete_pages"
    assert "combined" not in summary(webull)


def test_missing_page_with_otherwise_valid_cache_suppresses_rates(tmp_path):
    job = feed(tmp_path / "webull", "UP", "DOWN")
    assert refresh(job.root)["status"] == "measured"
    next(job.pages.glob("DOWN-M5/*.gz")).unlink()
    result = refresh(job.root)
    assert result["status"] == "incomplete_pages"
    assert result["invalid"] == [["backfill-bars", "manifest_mismatch"]]
    assert "combined" not in summary(job.root)


def test_changing_first_seen_after_the_freeze_cannot_move_the_cutoff(tmp_path):
    job = feed(tmp_path / "webull", "UP", "DOWN")
    modified = roster("UP", "DOWN")
    modified[0]["first_seen"] = "2026-12-07"
    write_json(job.root / "backfill-roster.json", modified)
    with pytest.raises(ValueError, match="roster"):
        refresh(job.root)
    with pytest.raises(ValueError, match="roster"):
        bulk.track_roster(job.root, NOW + timedelta(days=7), job.get_bars)


def test_legacy_reach_can_be_recovered_but_recorded_absence_and_raw_data_stay_intact(tmp_path):
    root = tmp_path / "research"
    data = tmp_path / "data"
    raw = rd.raw_day_lines(DAY, symbol="UP", reach=False)
    for step in raw:
        if step.get("snapshots"):
            step["snapshots"].append({**step["snapshots"][0], "symbol": "DOWN", "reach_rules": None})
    path = rd.write_lines(data, DAY, raw)
    original = path.read_bytes()
    store = RecordedStore(root, data)
    tomorrow = DAY + timedelta(days=1)
    store.refresh(tomorrow)
    before, = store.days()
    job = feed(root / "webull", "UP", "DOWN")
    result = store.refresh(tomorrow)
    after, = store.days()
    assert result["compacted_now"] == 1 and after["hash"] == before["hash"]
    assert after["fingerprint"] != before["fingerprint"] and path.read_bytes() == original
    assert store.refresh(tomorrow)["compacted_now"] == 0
    rows = next(step["snapshots"] for step in store.steps(DAY.isoformat())
                if step.get("snapshots") and step["time"] >= rd.at(DAY, "09:30:00").isoformat())
    assert rows[0]["premarket_range"] == pytest.approx(30)
    assert rows[1]["reach_rules"] is None
    assert not any("borrow" in step for step in store.steps(DAY.isoformat()))
    assert read_json(job.path)["promotion_eligible"] is False
