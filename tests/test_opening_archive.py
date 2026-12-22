from dataclasses import asdict, replace
from datetime import timedelta

import pytest

from god_help_tradebot import main_research, opening_archive as audit
from god_help_tradebot.history_partitions import database, pack, save_page
from god_help_tradebot.research import read_json, write_json
from god_help_tradebot.screen import MarketSnapshot, rank_opening_profiles
from god_help_tradebot.selection_signals import INTERVAL, REACH_RULES
from test_main_research import BELL, CONFIG, stock

DAY = BELL.date().isoformat()
PRE = BELL - INTERVAL
END = BELL + 3*INTERVAL
NO_TOUCH = (10, 10.5, 9.5, 10, 1_000)


@pytest.mark.parametrize("side,bar,expected", [
    ("long", (10, 13, 9.1, 11, 100), "target"), ("long", (10, 12, 9, 11, 100), "stop"),
    ("short", (10, 10.9, 7, 8, 100), "target"), ("short", (10, 11, 8, 10, 100), "stop"),
    ("long", (10, 13, 9, 11, 100), "ambiguous_stop"), ("short", (10, 11, 7, 8, 100), "ambiguous_stop"),
])
def test_contiguous_before_gap_only(side, bar, expected):
    path = {BELL.timestamp(): bar, (END-INTERVAL).timestamp(): bar}
    event = audit.label(path, BELL, END, side, CONFIG)
    assert event.result == expected and event.through == (BELL+INTERVAL).isoformat()
    path[BELL.timestamp()] = NO_TOUCH
    gap = audit.label(path, BELL, END, side, CONFIG)
    assert gap.result == "unmeasured" and gap.evidence == "gap_before_touch"
    path[(BELL+INTERVAL).timestamp()] = (*bar[:-1], 0)
    assert audit.label(path, BELL, END, side, CONFIG).result == "unmeasured"
    path[(BELL+INTERVAL).timestamp()] = NO_TOUCH
    assert audit.label(path, BELL, END, side, CONFIG).result == expected
    path[(END-INTERVAL).timestamp()] = NO_TOUCH
    assert audit.label(path, BELL, END, side, CONFIG).result == "neither"
    del path[BELL.timestamp()]
    assert audit.label(path, BELL, END, side, CONFIG).result == "unmeasured"


def test_m1_resolution_requires_exact_positive_contiguous_ohlcv():
    fine = {570+i: (10, 10.5, 9.5, 10, 20) for i in range(5)}
    fine[570] = (10, 13, 9.1, 10, 20)
    fine[571] = (10, 10, 9, 10, 20)
    coarse = {BELL.timestamp(): (10, 13, 9, 10, 100)}
    def measure():
        return audit.label(coarse, BELL, END, "long", CONFIG, finer=lambda t: fine)
    assert measure().result == "target" and measure().evidence == "matched_m1"
    fine[570], fine[571] = fine[571], fine[570]
    assert measure().result == "stop"
    fine[570] = (10, 13, 9, 10, 20)
    assert measure().result == "ambiguous_stop"
    fine[570] = (10, 11, 9, 10, 21)
    assert measure().result == "ambiguous_stop"
    del fine[574]
    assert measure().result == "ambiguous_stop"


def test_real_m1_resolution_both_stamps_rejects_synthetic_or_partial_pages(tmp_path):
    from test_strategy_lab import write_m1

    root = tmp_path/"webull"/"bars"
    path = root/"TEST-M1"/(DAY+".json")
    for shift in (0, 1):
        write_m1(tmp_path, "TEST", BELL.date(), shift=shift)
        page = read_json(path)
        page["bars"][0]["high"] = 130
        page["bars"][1]["low"] = 90
        write_json(path, page)
        minute = audit._minutes(root, "TEST", BELL, BELL.replace(hour=15, minute=55))
        assert len(minute) == 5 and minute[570][1] == 130 and minute[571][2] == 90
        page["bars"][0]["synthetic"] = True
        write_json(path, page)
        assert not audit._minutes(root, "TEST", BELL, BELL.replace(hour=15, minute=55))
        page["bars"][0].pop("synthetic")
        write_json(path, dict(page, partial=True))
        assert not audit._minutes(root, "TEST", BELL, BELL.replace(hour=15, minute=55))


def snap(name, change=11, **kwargs):
    return replace(MarketSnapshot(name, 10, change, 800_000, 100_000, 9.99, 10.01, 9, 15,
                                  prior_session_range=26, premarket_range=31,
                                  reach_rules=REACH_RULES, reach_asof=PRE.isoformat()), **kwargs)


def test_exact_rank_gap_counterexamples_both_boards_and_near_controls():
    snaps = [snap(n) for n in ("AA", "BB", "CC", "DD")]
    snaps += [snap("NEG", -1), snap("FALL", -10), snap("NEAR", prior_session_range=24),
              snap("MISS", premarket_range=29), snap("UNKNOWN", prior_session_range=None)]
    rows = audit._freeze(snaps, PRE, BELL, CONFIG, "recorded")
    eligible = [r for r in rows if r["cohort"] == "eligible"]
    assert [r["symbol"] for r in eligible] == list(dict.fromkeys(
        p.candidate.snapshot.symbol for p in rank_opening_profiles(snaps, CONFIG)))
    assert sum(r["side_rank"] > 3 for r in eligible) == 2
    by_name = {r["symbol"]: r for r in rows}
    assert by_name["NEG"]["side"] == "long" and by_name["NEG"]["gap_side"] == "short"
    assert by_name["AA"]["side"] == "short" and by_name["AA"]["gap_side"] == "long"
    assert by_name["FALL"]["board"] == "losers" and by_name["FALL"]["profile"] == "loser"
    assert by_name["NEAR"]["cohort"] == "prior_control"
    assert by_name["MISS"]["cohort"] == "premarket_control"
    assert by_name["UNKNOWN"]["cohort"] == "unknown_range"


class Recorded:
    @staticmethod
    def safe(symbol):
        return symbol != "SPLIT"

    @staticmethod
    def halted(symbol, when):
        return symbol == "HALT"

    @staticmethod
    def reach(symbol, when):
        return dict(prior_session_range=26, premarket_range=31, reach_rules=REACH_RULES,
                    reach_asof=audit.reach_cutoff(when).isoformat())

    @staticmethod
    def _load(symbol):
        return [BELL.timestamp(), (BELL+INTERVAL).timestamp()], [10, 10.5, 7, 8, 100, 10, 11, 9, 10, 100]


def test_poll_join_preserves_clock_and_one_paired_vote(tmp_path):
    scans = [(PRE, [snap("JOIN", prior_session_range=None), snap("HALT"), snap("SPLIT"),
                    snap("BAD", reach_asof=BELL.isoformat()), snap("DUP"), snap("DUP")]),
             (BELL, [snap("JOIN"), snap("LATE")]),
             (BELL+timedelta(minutes=3), [snap("TOO_LATE")])]
    rows, counters = audit._recorded(DAY, scans, Recorded(), tmp_path, CONFIG, lambda: None)
    assert counters["reconstructed"] == 1 and counters["invalid_evidence"] == 1
    assert counters["excluded_identity_action_or_halt"] == 2 and counters["duplicate_symbol"] == 2
    assert [r["symbol"] for r in rows] == ["JOIN", "LATE"]
    assert rows[0]["labels"]["short"]["result"] == "target"
    assert rows[0]["labels"]["long"]["result"] == "stop"
    assert rows[1]["entry_proxy"] == (BELL+INTERVAL).isoformat()
    assert rows[1]["labels"]["short"]["result"] == "stop"
    report = audit._summarize(rows)["recorded"]
    assert report["short/candidates"] == 2 and report["short/sessions"] == 1
    assert report["mixed_winner/short/target"] == 1 and report["mixed_winner/short/stop"] == 0


def test_integrated_prefix_clock_average_cache_and_incumbent(tmp_path):
    stock(tmp_path, missing=True)
    write_json(tmp_path/"backfill-roster.json", [dict(symbol="TEST", first_seen="2026-12-01")])
    report = main_research.build(tmp_path)
    assert report["status"] == "measured"
    assert report["sides"]["long"]["range"]["all_days"]["unmeasured"] == 1
    projected, = [r for r in report["_adaptive_scans"] if r["tier"] == "main"]
    assert projected["outcome"] == "target" and projected["evidence"] == "prefix_before_gap"
    assert projected["relative_volume"] is not None
    extra = report["opening_archive"]
    assert extra["status"] == "measured" and extra["counts"]["prior_daily_average"] == 3
    path = tmp_path/"opening-archive"/(DAY+".json")
    frozen = read_json(path)
    assert frozen["promotion_eligible"] is False
    assert [r["source"] for r in frozen["payload"]["rows"]] == ["09:15", "09:25", "09:30"]
    assert frozen["payload"]["rows"][0]["average_volume"] == 156_000
    assert frozen["payload"]["rows"][-1]["labels"]["long"]["result"] == "unmeasured"
    assert main_research.build(tmp_path)["opening_archive"]["recomputed"] == 0
    frozen["payload"]["rows"][0]["price"] = 20
    write_json(path, frozen)
    assert main_research.build(tmp_path)["opening_archive"]["recomputed"] == 1
    assert read_json(path)["payload"]["rows"][0]["price"] != 20


def test_supplement_and_scan_join_uses_dated_roster_only_and_resumes(tmp_path, monkeypatch):
    """A later import can repair a path but cannot backdate roster membership."""
    now = BELL+timedelta(hours=10)
    polls = [dict(time=t.isoformat(), snapshots=[asdict(snap("NEW", prior_session_range=None, premarket_range=None))])
             for t in (PRE, PRE, BELL)]
    with database(tmp_path, write=True, create=True) as db, db:
        db.execute("INSERT INTO inputs VALUES(1,?,?,?,?,?,?,?)", ("scan", DAY, "v1", now.isoformat(), len(polls),
                                                                  *reversed(pack(polls))))
        db.execute("INSERT INTO seen VALUES(1,?,?,?)", ("NEW", "long", PRE.isoformat()))
        for symbol in ("NEW", "LATER"):
            for day in range(1, 4):
                opened = BELL.replace(day=day)
                rows = [[int((opened+i*INTERVAL).timestamp()), 10, 11.5, 8.5, 10, 1_000] for i in range(78)]
                save_page(db, symbol, opened.date().isoformat(), rows, "test", now)
            rows = [[int((BELL-i*INTERVAL).timestamp()), 10, 15, 9, 11.1, 100_000] for i in range(4, 0, -1)]
            rows += [[int(BELL.timestamp()), 10, 10.5, 7, 8, 100]]
            save_page(db, symbol, DAY, rows, "test", now)
    # Incomplete data as of the first call, no legacy roster, but the
    # timestamped recording is independent evidence that NEW was observed.
    real = audit.monotonic
    ticks = iter([0.]*5)
    monkeypatch.setattr(audit, "monotonic", lambda: next(ticks, 10.))
    partial = audit.report(tmp_path, {}, CONFIG, {}, "fixture", 5.)
    assert partial["status"] == "processing" and "by_clock" not in partial
    monkeypatch.setattr(audit, "monotonic", real)
    report = audit.report(tmp_path, {}, CONFIG, {}, "fixture", float("inf"))
    assert report["status"] == "measured" and report["counts"]["duplicate_or_disordered_poll"] == 1
    assert set(report["by_clock"]) == {"recorded"}
    assert report["by_clock"]["recorded"]["short/target"] == 1
    with database(tmp_path, write=True) as db, db:
        db.execute("INSERT INTO inputs VALUES(2,?,?,?,?,?,?,?)",
                   ("board", "2026-12-03", "v2", now.isoformat(), 1, *reversed(pack([]))))
        db.execute("INSERT INTO seen VALUES(2,?,?,?)", ("NEW", "short", PRE.replace(day=3).isoformat()))
    refreshed = audit.report(tmp_path, {}, CONFIG, {}, "fixture", float("inf"))
    assert refreshed["status"] == "measured"
    assert refreshed["by_clock"]["09:25"]["short/target"] == 1
    assert refreshed["by_clock"]["09:30"]["short/unmeasured"] == 1
    assert refreshed["by_clock"]["recorded"]["short/target"] == 1
    assert refreshed["recomputed"] < refreshed["days"]
