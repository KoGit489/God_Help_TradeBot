import json
import runpy
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pytest

from god_help_tradebot.schedule import EASTERN, get_trading_session
from god_help_tradebot.selection_signals import INTERVAL, SelectionArchive

audit = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "audit_reach.py"))["audit"]


def _archive(root, symbol, day, *, outcome="target", pre_high=13, count=None, previous_close=9):
    rows = []

    def add(stamp, opening, high, low, close):
        rows.append(dict(time=stamp.isoformat(), open=opening, high=high, low=low, close=close, volume=1))

    # The three preceding sessions intentionally cross the Thanksgiving holiday for the half-day test.
    prior = day
    for _ in range(3):
        prior -= timedelta(days=1)
        while (session := get_trading_session(prior)) is None:
            prior -= timedelta(days=1)
        for i in range(int((session.market_close - session.market_open) / INTERVAL)):
            add(session.market_open + i * INTERVAL, 9, 12, 9, previous_close)
    session = get_trading_session(day)
    add(session.market_open - INTERVAL, 10, pre_high, 10, 10)
    n = int((session.market_close - session.market_open) / INTERVAL) - 1
    for i in range(count if count is not None else n):
        high = 13 if i == 0 and outcome in ("target", "both") else 10
        low = 9 if i == 0 and outcome in ("stop", "both") else 10
        add(session.market_open + i * INTERVAL, 10, high, low, 10)
    # This last candle spans the scheduled market exit and must never score a target.
    add(session.market_close - INTERVAL, 10, 15, 10, 10)
    folder = root / f"{symbol}-M5"
    folder.mkdir()
    (folder / "page.json").write_text(json.dumps({
        "source": "Webull OpenAPI", "symbol": symbol, "adjustment": "unadjusted", "bars": rows,
    }), encoding="utf-8")


@pytest.mark.parametrize("day", [date(2026, 11, 27), date(2026, 12, 7)])
def test_audit_measures_only_opening_gainers_and_stops_first(tmp_path, day, monkeypatch):
    _archive(tmp_path, "WIN", day)
    _archive(tmp_path, "BOTH", day, outcome="both")
    _archive(tmp_path, "CLOSE", day, outcome="neither")
    _archive(tmp_path, "BASE", day, outcome="stop", pre_high=11)
    _archive(tmp_path, "FLAT", day, previous_close=10)
    _archive(tmp_path, "THIN", day, count=20)
    calls = []
    original = SelectionArchive.reach

    def record(self, symbol, when):
        calls.append((symbol, when))
        return original(self, symbol, when)

    monkeypatch.setattr(SelectionArchive, "reach", record)
    result = audit(tmp_path, day, day)
    assert result["baseline"] == dict(symbol_days=4, days=1, targets=1, stops=2,
                                      ambiguous_stops=1, neither=1, target_rate=.25)
    assert result["gated"] == dict(symbol_days=3, days=1, targets=1, stops=1,
                                   ambiguous_stops=1, neither=1, target_rate=1/3)
    assert result["coverage"]["insufficient_path"] == 1
    assert result["coverage"]["gated_complete_paths"] == 3
    assert calls == [(symbol, datetime.combine(day, time(9, 30), EASTERN))
                     for symbol in ("BOTH", "CLOSE", "WIN")]


def test_audit_requires_sufficient_unambiguous_prints(tmp_path):
    day = date(2026, 12, 7)
    _archive(tmp_path, "ENOUGH", day, count=60)
    _archive(tmp_path, "CONFLICT", day, count=60)
    path = tmp_path / "CONFLICT-M5" / "page.json"
    data = json.loads(path.read_text())
    data["bars"].append({**data["bars"][-2], "high": 11})
    path.write_text(json.dumps(data))
    report = audit(tmp_path, day, day)
    assert report["coverage"]["insufficient_path"] == 1
    assert report["gated"]["targets"] == report["baseline"]["symbol_days"] == 1
    assert report["coverage"]["gated_complete_paths"] == 0


def test_short_audit_deduplicates_supplemental_pages_and_counts_adverse_ties(tmp_path):
    day = date(2026, 12, 7)
    recent = tmp_path / "forward-bars"
    recent.mkdir()
    _archive(tmp_path, "UP", day)
    for name, high in [("DROP", 10), ("TIE", 11)]:
        _archive(tmp_path, name, day, previous_close=11)
        path = tmp_path / f"{name}-M5" / "page.json"
        data = json.loads(path.read_text())
        data["bars"][-78].update(high=high, low=7)
        path.write_text(json.dumps(data))
        (recent / path.parent.name).mkdir()
        (recent / path.parent.name / path.name).write_bytes(path.read_bytes())
    result = audit(tmp_path, day, day, side="short", supplemental=recent)
    assert result["baseline"] == result["gated"] == dict(symbol_days=2, days=1, targets=1, stops=1,
                                                          ambiguous_stops=1, neither=0, target_rate=.5)
    assert result["quarters"]["2026-Q4"] == result["complete_paths"]
    assert result["complete_paths"]["gated"]["distinct_symbols"] == 2


def test_dual_study_reads_each_ticker_once_and_excludes_same_day_discoveries(tmp_path, monkeypatch):
    from god_help_tradebot.reach_study import audit_both

    day = date(2026, 12, 7)
    for symbol in ("NEW", "OLD", "UNKNOWN"):
        _archive(tmp_path, symbol, day)
    _archive(tmp_path, "DROP", day, previous_close=11)
    read = []
    original = SelectionArchive._load

    def record(archive, symbol):
        if symbol not in archive.cache:
            read.append(symbol)
        return original(archive, symbol)

    monkeypatch.setattr(SelectionArchive, "_load", record)
    result = audit_both(tmp_path, day, day, first_seen={"NEW": day.isoformat(), "OLD": "2026-12-04",
                                                       "DROP": "2026-12-08"})
    assert len(read) == len(set(read)) == 4
    assert result["long"]["baseline"]["symbol_days"] == 3
    assert result["long"]["after_first_seen"]["gated"]["symbol_days"] == 1
    assert result["long"]["after_first_seen"]["quarters"]["2026-Q4"]["gated"]["targets"] == 1
    assert result["short"]["baseline"]["symbol_days"] == 1
    assert result["short"]["after_first_seen"]["baseline"]["target_rate"] is None
    assert not any(side["promotion_eligible"] for side in result.values())


def test_merge_symbol_batches_counts_days_once_without_rereading_any_pages(tmp_path, monkeypatch):
    from god_help_tradebot.reach_study import audit_both, merge_reports

    day = date(2026, 12, 7)
    _archive(tmp_path, "WIN", day)
    _archive(tmp_path, "BOTH", day, outcome="both", count=60)
    _archive(tmp_path, "PRE", day, pre_high=11)
    _archive(tmp_path, "DOWN", day, previous_close=11)
    seen = {"WIN": "2026-12-04", "BOTH": day.isoformat(), "DOWN": "2026-12-01"}
    reference = audit_both(tmp_path, day, day, first_seen=seen)
    batches = [audit_both(tmp_path, day, day, symbols=symbols, first_seen=seen)
               for symbols in (["BOTH"], ["DOWN", "PRE"], ["WIN", "WIN"])]
    mismatch = audit_both(tmp_path, day, day + timedelta(days=1), symbols=["PRE"])
    monkeypatch.setattr(SelectionArchive, "_load", lambda *args: pytest.fail("Re-read bars while merging"))
    loaded = json.loads(json.dumps(batches, allow_nan=False))
    assert merge_reports(iter(loaded)) == reference
    assert merge_reports([merge_reports(loaded[:2], keep_partial=True), loaded[2]]) == reference
    assert reference["long"]["gated"]["target_rate"] == .5
    assert reference["long"]["complete_paths"]["gated"]["target_rate"] == 1
    assert reference["long"]["gated"]["days"] == 1
    with pytest.raises(ValueError, match="Overlapping"):
        merge_reports([loaded[0], loaded[0]])
    with pytest.raises(ValueError, match="mismatched"):
        merge_reports([loaded[0], mismatch])
    with pytest.raises(ValueError, match="explicit"):
        merge_reports([reference])


def test_discovery_file_accepts_roster_or_mapping(tmp_path):
    dates = runpy.run_path(str(Path(__file__).resolve().parents[1] / "scripts" / "audit_reach.py"))["_discovery_dates"]
    path = tmp_path / "seen.json"
    path.write_text(json.dumps({"TEST": "2026-12-04"}))
    assert dates(path) == {"TEST": "2026-12-04"}
    path.write_text(json.dumps({"roster": [{"symbol": "TEST", "first_seen": "2026-12-07"},
                                           {"symbol": "TEST", "first_seen": "2026-12-04"}]}))
    assert dates(path) == {"TEST": "2026-12-04"}
