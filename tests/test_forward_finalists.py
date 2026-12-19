"""Forward opening comparisons use a frozen slate and a strictly later source book."""
import json

import pytest
import recorded_days as rd
from test_parallel_sim import BELL, CLOSE, DAY, at, pick

from god_help_tradebot import forward_finalists as ff, shadow_replay
from god_help_tradebot.borrow_evidence import SOURCE
from god_help_tradebot.capture_health import gap_path
from god_help_tradebot.finalists import _collect
from god_help_tradebot.screen import MarketSnapshot, ProfiledCandidate, RankedCandidate
from god_help_tradebot.shadow_capture import _ranked
from god_help_tradebot.shadow_sim import CONFIG


def nominee(symbol, rank, side="long", *, t=0, main=True, **kwargs):
    snap = rd.snapshot_row(symbol, 10, 300_000, DAY if main else None)
    return pick(symbol, side, rank=rank, snapshot=snap, main=main, reach_ready=main, delayed=False,
                promotion_eligible=False, observed_at=at(t).isoformat(), time=at(t).isoformat(), **kwargs)


def book(symbol, t, price, *, stamp=None, size=100):
    q = rd.quote_row(symbol, price, at(t if stamp is None else stamp), size=size)
    return dict(time=at(t).isoformat(), quotes=[q], source="webull_sandbox_stream",
                promotion_eligible=False, delayed=False)


def profile(symbol, expires=55):
    return dict(symbol=symbol, source=SOURCE, status="OC", easy_to_borrow=True, shortable=True,
                asof=at(-1).isoformat(), available_at=BELL.isoformat(), expires_at=at(expires).isoformat())


def review(path, rows):
    raw = rd.write_lines(path / "shadow", DAY, sorted(rows, key=lambda r: r["time"]))
    original = raw.read_bytes()
    result = shadow_replay.replay(path, DAY, CLOSE)
    assert raw.read_bytes() == original
    report = result["decision_context"]["forward_finalists"]
    assert report["promotion_eligible"] is False
    _collect("main", report["finalists"])
    return report


def group(report, name="joint"):
    return [r for r in report["finalists"] if r["group"] == name]


def test_predecision_target_and_late_receipt_cannot_fill_or_change_inputs(tmp_path):
    early = [nominee("A", 1), book("A", 1, 10), book("A", 15, 14)]
    # The late book's quote timestamp equals the decision. It can never be the entry.
    early += [book("A", 16, 17, stamp=15), book("A", 17, 10)]
    up, = group(review(tmp_path, early + [book("A", 20, 14)]))
    down, = group(review(tmp_path, early + [book("A", 20, 8), book("A", 21, 14)]))
    assert up["time"] == down["time"] == at(15).isoformat()
    assert up["outcome"] == "target" and up["net_return"] == pytest.approx(.29974, abs=.001)
    assert down["outcome"] == "stop" and down["net_return"] < -.19
    assert up["gave_back"] is False and down["gave_back"] is None
    for field in ("remaining", "safety", "persistence", "retention"):
        assert up[field] == down[field] and 0 <= up[field] <= 1
    assert up["decision_books"] == 2
    assert "forward_finalists" not in shadow_replay.replay(tmp_path, DAY, at(21))["decision_context"]


def test_first_slates_remain_distinct_without_later_or_better_covered_replacements(tmp_path):
    roster = [nominee("A", 1, watched=False), nominee("B", 2, "short"), nominee("C", 3), nominee("D", 5),
              nominee("E", 6), nominee("F", 1, t=1), nominee("B", 2, "short", t=1, short_evidence=profile("B")),
              nominee("X", 1, main=False)]
    books = [book(s, t, p) for s in "BCDEFX" for t, p in ((16, 10), (18, 6 if s == "B" else 14))]
    result = review(tmp_path, roster + books)
    assert [r["symbol"] for r in group(result)] == ["A", "B", "C"]
    assert [r["symbol"] for r in group(result, "long")] == ["A", "C", "D"]
    assert [r["recorded_rank"] for r in group(result, "long")] == [1, 3, 5]
    assert [r["attrition"] for r in group(result)] == ["no_entry_book", "borrow_unknown", None]
    assert [r["symbol"] for r in result["discovery"]["comparison"]] == ["X"]
    ctx = {str(DAY): {"forward_finalists": result}, "legacy": {}}
    summary = ff.discovery(ctx)
    joint = summary["groups"]["joint"]
    assert joint["slots"] == 5 and joint["subscription_overflow"] == 1
    assert joint["depth"]["3"]["incomplete"] == 1 and joint["depth"]["all"]["any_target_rate"] is None
    assert joint["depth"]["10"]["undersized"] == summary["missing_forward_rosters"] == 1
    assert ff.discovery(ctx, {str(DAY)})["groups"]["joint"]["slots"] == 0


def test_bearish_specialist_freezes_dated_borrow_failed_bounce_and_squeeze(tmp_path):
    rows = [nominee(s, i, "short", short_evidence=profile(s)) for i, s in enumerate("ABC", 1)]
    rows += [nominee("D", 1, "short", main=False, short_evidence=profile("D"))]
    for s in "ABCD":
        prices = {"A": [10, 11, 12], "D": [10, 11, 9]}.get(s, [10, 10, 10])
        rows += [book(s, 5*i, p, size=i if s != "D" else 10-i) for i, p in enumerate(prices, 1)]
        rows += [book(s, 16, 10), book(s, 20, 6)]
    shares = [dict(symbol=s, asof=BELL.isoformat(), source="fixture", available_at=at(1).isoformat(),
                   received_at=at(1 if s == "A" else 16).isoformat(), float_shares=1000, shares_short=200)
              for s in ("A", "B")]
    rd.write_lines(tmp_path / "fundamentals", DAY, shares)
    result = review(tmp_path, rows)
    a, b, _ = group(result, "short")
    assert a["squeeze"] and a["short_interest"] == .2 and b["squeeze"] is None
    leader = group(result, "bearish")[0]
    assert leader["symbol"] == "D" and leader["failed_bounce"] and leader["bid_withdrawal"]
    assert leader["outcome"] == "target" and leader["net_return"] > .29
    assert [r["symbol"] for r in group(result)] == ["A", "B", "C"]


def test_short_requires_dated_evidence_at_both_decision_and_entry(tmp_path):
    rd.write_lines(tmp_path, DAY, [
        dict(time=at(10).isoformat(), short_evidence={"C": profile("C")}),
        dict(time=at(16).isoformat(), short_evidence={"B": profile("B")})])
    rows = [nominee("A", 1, "short", short_evidence=profile("A", 16)), nominee("B", 2, "short"),
            nominee("C", 3, "short")]
    rows += [book(s, t, p) for s in "ABC" for t, p in ((17, 10), (20, 6))]
    a, b, c = group(review(tmp_path, rows))
    assert a["decision_borrow"] == "easy_to_borrow" and a["outcome"] == "unmeasured"
    assert b["decision_borrow"] == "unknown" and b["outcome"] == "unmeasured"
    assert c["outcome"] == "target"


def test_covered_closing_mark_counts_giveback_after_round_trip_costs(tmp_path):
    end = int((CLOSE - BELL).total_seconds()) - 60
    rows = [nominee("A", 1), nominee("B", 2), nominee("C", 3)]
    for s in "ABC":
        rows += [book(s, t, 10.5 if t > 16 and s != "B" else 10) for t in range(16, end, 29)]
        rows += [book(s, end, 11 if s == "C" else 10)]
    a, b, c = group(review(tmp_path, rows))
    assert all(r["outcome"] == "neither" for r in (a, b, c))
    assert a["gave_back"] is True and a["net_return"] < 0
    assert b["gave_back"] is None and c["gave_back"] is False and c["net_return"] > .09


def test_capture_slots_detect_interrupted_rosters_despite_duplicate_profiles(tmp_path):
    main = [ProfiledCandidate(RankedCandidate(MarketSnapshot(**rd.snapshot_row(s, 10, 300_000, DAY)), .5),
                              "momentum" if i else "prepop") for i, s in enumerate("AABC")]
    rows = [dict(r, observed_at=BELL.isoformat(), time=BELL.isoformat(), promotion_eligible=False, delayed=False)
            for r in _ranked(main, [], CONFIG)]
    assert [r["rank"] for r in rows] == [1, 3, 4]
    assert [r["side_slot"] for r in rows] == [1, 2, 3]
    assert len(group(review(tmp_path, rows))) == 3
    for index in range(3):
        missing = [r for i, r in enumerate(rows) if i != index]
        report = review(tmp_path, missing)
        assert not report["finalists"] and "joint" in report["incomplete_rosters"]
    assert not group(review(tmp_path, [nominee("A", 2), nominee("B", 3)]))


def test_bad_indicator_or_censored_record_cannot_suppress_ordinary_shadow_replay(tmp_path, monkeypatch):
    rows = [nominee("A", 1), book("A", 16, 10), book("A", 18, 14)]
    impaired = gap_path(tmp_path, DAY)
    impaired.parent.mkdir(parents=True)
    impaired.touch()
    row, = group(review(tmp_path, rows))
    assert row["attrition"] == "impaired"
    monkeypatch.setattr(ff, "_features", lambda *args: 1/0)
    result = shadow_replay.replay(tmp_path, DAY, CLOSE)
    assert result["rows"][0]["exit"] == "target"
    assert result["decision_context"]["forward_finalists"]["status"] == "invalid"
    json.dumps(result, allow_nan=False)
