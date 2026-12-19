"""Integrated checks of the separate offline, live and promotion inventories."""
import json
from datetime import timedelta
from types import SimpleNamespace

import recorded_days as rd
from test_parallel_sim import BELL, CLOSE, DAY, at, pick

from god_help_tradebot import shadow_study as study
from god_help_tradebot import shadow_worker as worker
from god_help_tradebot.execution_lab import run_execution_lab
from god_help_tradebot.research import ResearchPipeline, read_json, write_json
from god_help_tradebot.shadow_sim import CONFIG, RULES

NOW = CLOSE + timedelta(hours=1)


def test_same_historical_pair_replays_two_sources_independently(tmp_path, monkeypatch):
    root = tmp_path / "research"
    data = tmp_path / "data"
    roster = pick(snapshot=rd.snapshot_row("ABC", 10, 300_000, DAY), observed_at=at(-1).isoformat(),
                  main=True, reach_ready=True, watched=True, promotion_eligible=False, delayed=False)
    rd.write_lines(data / "shadow", DAY, [roster])
    q, t = tmp_path / "quotes", tmp_path / "trades"
    first = dict(t="2025-11-28T14:30:00Z", bp=10, ap=10, bs=100, c=["R"], z="C", **{"as": 100})
    last = dict(first, t="2025-11-28T14:30:11Z", bp=14, ap=14.05)
    tick = dict(t="2025-11-28T14:30:06Z", p=10, s=10, c=["@"], z="C")
    q.write_text(json.dumps(dict(symbol="ABC", quotes=[first, last], next_page_token=None)))
    t.write_text(json.dumps(dict(symbol="ABC", trades=[tick], next_page_token=None)))
    assert study.tick_history.import_files(root/"ticks", DAY, "ABC", q, t)["status"] == "complete"
    monkeypatch.setattr(study.preopen_history, "build", lambda *a, **kw: {
        "status": "measured", "covered": 1, "rows": [pick(side="short")]})
    first = study.refresh(root, data, NOW)
    assert first["forward"]["long"]["missing_books"] == 1
    assert first["historical_pairs"] == first["historical_sessions"] == 1
    rebuilt = first["reconstructions"]["alpaca_file_unverified"]
    assert rebuilt["forward"]["long"]["exits"] == {"target": 1}
    assert rebuilt["preopen_m5"]["short"]["exits"] == {"stop": 1}
    assert rebuilt["preopen_m5"]["short"]["unverified_borrow"] == 1
    assert not first["promotion_eligible"]
    monkeypatch.setattr(study.tick_history, "events", lambda *a: 1/0)
    assert study.refresh(root, data, NOW)["fingerprint"] == first["fingerprint"]
    pipeline = ResearchPipeline(root, data)
    pipeline.initialize(CONFIG)
    pipeline.run(NOW)
    run_execution_lab(root, data, CONFIG, NOW, lambda *args: None, budget_seconds=15, starting_cash=10000)
    lab = read_json(root/"strategy-lab.json")
    report = read_json(root/"report.json")
    assert report["parallel_research"] == lab["parallel_research"] == first
    for key in ("alternative_coverage", "locked_validation", "paper_paths", "opportunity_attribution"):
        assert first[key]["promotion_eligible"] is False
    trials = first["finalist_research"]
    assert trials["status"] == "collecting" and trials["promotion_eligible"] is False
    assert set(trials["forward"]) == set(trials["historical"]) == {"main", "fallback"}
    assert not first["main_research"]["forward_discovery"]["promotion_eligible"]
    assert "main_finalists" not in first["main_research"]
    assert "finalists" not in first["fallback_research"]
    assert "finalists" not in first["fallback_research"]["historical"]
    assert first["opportunity_attribution"]["by_side"]["long"]["covered"] == 0
    assert not first["paper_paths"]["sessions"]
    assert lab["inventory"]["eligible_days"] == report["recorded"]["eligible_days"] == 0
    assert not lab["published"] and not (root/"promotion.json").exists()
    assert "parallel_research" not in read_json(root/"state.json")


def test_live_refresh_never_sees_next_book_and_cannot_change_history(tmp_path):
    data = tmp_path/"data"
    root = tmp_path/"research"
    roster = pick(snapshot=rd.snapshot_row("ABC", 10, 300_000, DAY), observed_at=BELL.isoformat(),
                  reach_ready=True, watched=True, promotion_eligible=False, delayed=False)
    rows = [dict(time=at(i).isoformat(), source="webull_sandbox_stream", quotes=[rd.quote_row("ABC", p, at(i))],
                 delayed=False, promotion_eligible=False) for i, p in ((1, 10), (10, 14))]
    raw = rd.write_lines(data/"shadow", DAY, [roster, *rows])
    original = raw.read_bytes()
    assert study.live(root, data, at(3))["rows"][0]["status"] == "open"
    second = study.live(root, data, at(12))
    assert second["rows"][0]["exit"] == "target"
    assert second == read_json(root/"shadow"/"current.json")
    assert raw.read_bytes() == original
    assert not (root/"shadow"/"summary.json").exists()


def test_scheduler_bounds_downloads_and_never_forwards_account_to_replay(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setenv("WEBULL_ACCOUNT_ID", "blocked")
    monkeypatch.setenv("WEBULL_API_SECRET", "sandbox")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "market-data")
    def start(cmd, **kw):
        calls.append((cmd, kw["env"]))
        return SimpleNamespace(poll=lambda: 0, returncode=0)
    monkeypatch.setattr(worker.subprocess, "Popen", start)
    root, data = tmp_path/"research", tmp_path/"data"
    observer = worker.ShadowWorker(root, data)
    observer.tick(BELL)
    assert not calls
    rd.write_lines(data/"shadow", DAY, [pick()])
    observer.next_check = 0
    observer.tick(at(10))
    assert calls[0][0][-1] == "live"
    assert not any(k.startswith(("APCA", "WEBULL")) for k in calls[0][1])
    observer.next_check = 0
    observer.tick(NOW)
    assert calls[1][0][-1] == "download"
    assert "WEBULL_ACCOUNT_ID" not in calls[1][1]
    observer.next_check = 0
    observer.tick(NOW)
    assert len(calls) == 2


def test_bounded_download_stops_at_limit_and_pause_marker(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(study, "_recent", lambda *a: None)
    monkeypatch.setattr(study, "off_hours", lambda *_: True)
    monkeypatch.setattr(study.tick_history, "available", lambda: True)
    def fetch(root, day, symbol, max_requests):
        calls.append((symbol, max_requests))
        return {"requests": max_requests, "status": "partial"}
    monkeypatch.setattr(study.tick_history, "collect", fetch)
    write_json(tmp_path/"shadow"/"requests.json", {"promotion_eligible": False, "rules": RULES,
               "pairs": [dict(symbol=s, day=DAY.isoformat()) for s in ("UP", "DOWN", "LATER")]})
    result = study.download(tmp_path, tmp_path, NOW, max_requests=7)
    assert calls == [("UP", 5), ("DOWN", 2)]
    assert result["requests"] == 7
    study.download(tmp_path, tmp_path, NOW, max_requests=1)
    assert calls[-1] == ("LATER", 1)
    (tmp_path/"shadow"/"pause").touch()
    assert study.download(tmp_path, tmp_path, NOW) is None
    assert len(calls) == 3


def test_profile_comparison_weights_days_equally_and_excludes_unknown_paths():
    from god_help_tradebot.shadow_replay import profiles
    base = dict(time=BELL.isoformat(), side="long", main=True, profile="momentum", status="closed",
                entry="10", path_gap=False, exit="target", net_per_share=3, borrow="not_required")
    other = dict(base, time="2025-12-01T09:30:00-05:00", exit="stop", net_per_share=-1)
    rows = [dict(base, symbol=s) for s in ("UP", "MORE", "THIRD")]
    result, = profiles(rows + [other, dict(other, path_gap=True), dict(other, side="short", borrow="unknown")])
    assert result["long"]["covered_sessions"] == 2
    assert result["long"]["covered_paths"] == 4
    assert result["long"]["equal_day_target_rate"] == 0.5
    assert result["long"]["equal_day_net_per_share"] == 1
    assert result["short"]["equal_day_target_rate"] is None
