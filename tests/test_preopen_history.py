from datetime import date
import json

import pytest

from god_help_tradebot.preopen_history import build
from god_help_tradebot.selection_signals import SelectionArchive
from test_audit_reach import _archive

DAY = date(2026, 11, 30)  # previous trading day closed at 13:00 ET


def _write(tmp_path, name, previous=9, **kw):
    bars = tmp_path / "bars"
    bars.mkdir(exist_ok=True)
    _archive(bars, name, DAY, previous_close=previous, **kw)
    return bars / f"{name}-M5" / "page.json"


def test_no_regular_path_required_and_no_future_direction_leakage(tmp_path):
    missing = _write(tmp_path, "MISS")
    rows = json.loads(missing.read_text())
    rows["bars"] = rows["bars"][:-78]
    assert "09:25" in rows["bars"][-1]["time"]
    assert "2026-11-27T12:55" in rows["bars"][41]["time"]
    missing.write_text(json.dumps(rows))
    down = _write(tmp_path, "DOWN", 11)
    # A contrary opening reversal ranks this as bullish in the older opening study.
    data = json.loads(down.read_text())
    data["bars"][-78].update(open=12)
    down.write_text(json.dumps(data))
    roster = [{"symbol": "DOWN", "first_seen": "2026-12-15"}]
    (tmp_path / "backfill-roster.json").write_text(json.dumps(roster))
    result = build(tmp_path)
    assert result["status"] == "measured" and not result["promotion_eligible"]
    short, long = result["rows"]
    assert short["first_seen"] == "2026-12-15" and short["symbol"] == "DOWN" and short["side"] == "short"
    assert long["first_seen"] is None and long["symbol"] == "MISS" and long["side"] == "long"
    for item in result["rows"]:
        assert item["time"] == item["reach_asof"] == "2026-11-30T09:30:00-05:00"
        assert item["premarket_close"] == 10
        assert not item["promotion_eligible"]
        assert "opening_price" not in item and "outcome" not in item


@pytest.mark.parametrize("rejection", ["flat", "missing_0925", "missing_prior", "no_volume", "pre_range",
                                       "history", "over_band", "conflict"])
def test_requires_two_real_prints_and_both_current_range_tests(tmp_path, rejection):
    path = _write(tmp_path, "ABC", 10 if rejection == "flat" else 9, pre_high=12 if rejection == "pre_range" else 13)
    data = json.loads(path.read_text())
    rows = data["bars"]
    if rejection == "missing_0925":
        rows[-79]["time"] = rows[-79]["time"].replace("09:25", "09:20")
    elif rejection == "missing_prior":
        rows.pop(41)
    elif rejection == "no_volume":
        rows[-79]["volume"] = 0
    elif rejection == "history":
        del rows[:78]
    elif rejection == "over_band":
        rows[-79].update(high=25, close=21)
    elif rejection == "conflict":
        rows.append({**rows[-79], "close": 11})
    path.write_text(json.dumps(data))
    report = build(tmp_path)
    assert report["status"] == "measured" and not report["rows"]


def test_budget_and_per_symbol_invalidation(tmp_path, monkeypatch):
    name = _write(tmp_path, "ABC")
    _write(tmp_path, "DEF")
    assert build(tmp_path, seconds=0)["status"] == "processing"
    report = build(tmp_path)
    assert report["recomputed"] == 2 and len(report["rows"]) == 2
    assert build(tmp_path)["recomputed"] == 0
    data = json.loads(name.read_text())
    del data["bars"][-79]
    name.write_text(json.dumps(data))
    changed = build(tmp_path)
    assert changed["recomputed"] == 1 and [row["symbol"] for row in changed["rows"]] == ["DEF"]
    monkeypatch.setattr(SelectionArchive, "_load", lambda *args: pytest.fail("unnecessary archive reload"))
    assert build(tmp_path)["rows"] == changed["rows"]


def test_unfinished_archives_withhold_the_entire_output(tmp_path):
    _write(tmp_path, "ABC")
    (tmp_path / "backfill.json").write_text('{"status": "collecting"}')
    assert build(tmp_path)["status"] == "processing"
    (tmp_path / "backfill.json").write_text('{"status": "finished", "pages": 1, "bytes": 10}')
    result = build(tmp_path)
    assert result["reason"] == "inconsistent_archive" and not result["rows"]
