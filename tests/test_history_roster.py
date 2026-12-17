import json
from datetime import date, datetime

from god_help_tradebot import history_roster
from god_help_tradebot.history_roster import build_roster
from god_help_tradebot.topmovers import MoverListArchive


def _poll(day, rows):
    return (json.dumps({"time": f"{day}T09:27:00-05:00", "snapshots": rows}) + "\n").encode()


def _snap(symbol, change, price=10):
    return {"symbol": symbol, "change_percent": change, "price": price}


def _mover(symbol, change, price):
    return {"symbol": symbol, "change_ratio": change, "price": price}


def test_balanced_across_symbols_sides_and_dates_independent_of_scan_order(tmp_path):
    days = ["2026-12-09", "2026-12-10", "2026-12-11"]
    scans = {}
    for i, day in enumerate(days):
        rows = [_snap(f"{prefix}{i}{j}", change) for j in range(5)
                for prefix, change in (("UP", 10 + j), ("DOWN", -20 - j))]
        scans[day] = rows
        (tmp_path / f"{day}.jsonl").write_bytes(_poll(day, rows))
    picks = build_roster(tmp_path, limit=12)
    assert [row["side"] for row in picks] == ["long", "short"] * 6
    assert [row["first_seen"] for row in picks] == [day for day in days for _ in range(2)] * 2
    for day, rows in scans.items():
        (tmp_path / f"{day}.jsonl").write_bytes(_poll(day, rows[::-1]))
    assert build_roster(tmp_path, limit=12) == picks
    assert build_roster(tmp_path, limit=5) == picks[:5]
    assert len(build_roster(tmp_path)) == 30
    assert build_roster(tmp_path, limit=0) == []


def test_earliest_source_and_side_survive_later_board_and_scan_reversals(tmp_path):
    day = date(2026, 12, 11)
    board = MoverListArchive(tmp_path / "top_movers")
    board.save(day, {
        "gainers:DAY_1": [_mover("first", 2, 30), _mover("TOP", 1, 40), _mover("RICH", 1, 41)],
        "losers:DAY_1": [_mover("DOWN", -.5, .5), _mover("LOW", -.5, .45)],
        "gainers:PRE_MARKET": [_mover("PRE", .2, 12)],
    }, datetime.fromisoformat("2026-12-12T06:15:00+00:00"))
    (tmp_path / f"{day}.jsonl").write_bytes(_poll(day, [_snap(" first ", -5)]))
    (tmp_path / "2026-12-14.jsonl").write_bytes(_poll("2026-12-14", [
        _snap("FIRST", 15), _snap("TOP", -2), _snap("DOWN", 7), _snap("LAST", -8)]))
    rows = build_roster(tmp_path)
    indexed = {r["symbol"]: (r["first_seen"], r["side"], r["source"]) for r in rows}
    assert len(rows) == len(indexed)
    assert indexed == {
        "FIRST": ("2026-12-11", "short", "scan"),
        "TOP": ("2026-12-12", "long", "top_movers"),
        "DOWN": ("2026-12-12", "short", "top_movers"),
        "PRE": ("2026-12-12", "long", "top_movers"),
        "LAST": ("2026-12-14", "short", "scan"),
    }


def test_malformed_out_of_band_and_oversized_lines_cannot_hide_later_scans(tmp_path, monkeypatch):
    assert not build_roster(tmp_path)
    monkeypatch.setattr(history_roster, "MAX_RECORD_BYTES", 512)
    day = "2026-12-11"
    broken = [_snap("NO$", 3), _snap("FLAT", 0), _snap("BAD", True), _snap("NAN", "NaN"),
              _snap("HI", 1, 20.01), _snap("CHEAP", 1, .99), None]
    (tmp_path / f"{day}.jsonl").write_bytes(
        b'{bad "snapshots" "change_percent"\n' + b"x" * 513 + _poll(day, [_snap("FRAGMENT", 2)])
        + _poll(day, broken) + _poll("2026-12-10", [_snap("WRONG", -3)])
        + _poll(day, [_snap("ABC", -3, 1), _snap("DEF", -2, 20), _snap("ABC", 1)]))
    (tmp_path / "top_movers").mkdir()
    (tmp_path / "top_movers" / f"{day}.json").write_bytes(b"bad")
    rows = build_roster(tmp_path)
    assert {row["symbol"] for row in rows} == {"ABC", "DEF"}
    assert [row["side"] for row in rows] == ["short", "short"]
