"""Dated instrument evidence, independent paper fills and fallback capital replays."""
import json
from threading import Event
from types import SimpleNamespace

import pytest
import recorded_days as rd
from test_fallback_study import CLOSE, DAY, SESSION, START, at, frame, leader, run

from god_help_tradebot import borrow_evidence as be, fallback_study as study, shadow_capture
from god_help_tradebot.paper import WEBULL_DEPTH_BASIS


def response(*rows):
    return SimpleNamespace(status_code=200, json=lambda: {"data": list(rows)})


STOCK = dict(symbol="ABC", status="OC", category="US_STOCK", shortable=True, easy_to_borrow=True)


def evidence(**changes):
    return be.profiles(response({**STOCK, **changes}), ["ABC"], START)


def test_profiles_fail_closed_on_ambiguity_missing_flags_and_clock_skew():
    row = evidence()["ABC"]
    assert be.availability(row, "ABC", at(0)) == "easy_to_borrow"
    assert be.availability(row, "ABC", at(-1)) == "unknown"
    assert be.availability(row, "ABC", at(60)) == "unknown"
    assert be.availability(row, "XYZ", START) == "unknown"
    assert be.profiles(response(STOCK, STOCK), ["ABC"], START) == {}
    for bad in (dict(symbol="XYZ"), dict(shortable=1), dict(easy_to_borrow="true"),
                dict(status=""), dict(asof=at(-62)), dict(available_at=at(1)), dict(delayed=True),
                dict(category="OPTION"), dict(synthetic=True), dict(expires_at=at(0))):
        assert evidence(**bad) == {}


def test_profile_worker_queries_market_data_only_and_dates_at_receipt(monkeypatch):
    stop, calls = Event(), []
    def lookup(names, category):
        calls.append((names, category))
        stop.set()
        return response(STOCK)
    client = SimpleNamespace(instrument=SimpleNamespace(list_instruments=lookup))
    monkeypatch.setattr(shadow_capture, "_market_only",
                        lambda config: SimpleNamespace(session=SimpleNamespace(data_client=client)))
    monkeypatch.setattr(be, "datetime", SimpleNamespace(now=lambda tz: START))
    reader = be.ProfileReader(SimpleNamespace(api_key="test", api_secret="test"), SESSION, stop)
    reader.offer(START, ["ABC", "ABC", "unacceptable,symbol"])
    reader.thread.join(timeout=2)
    assert calls == [("ABC", "US_STOCK")]
    assert reader.latest(at(0), ["ABC"]) == evidence()
    assert reader.latest(at(60), ["ABC"]) == {}


@pytest.mark.parametrize("changes,tag,borrow", [
    ({}, "easy_to_borrow", "confirmed"),
    (dict(easy_to_borrow=None), "shortable_only", "unknown"),
    (dict(easy_to_borrow=False), "not_easy_to_borrow", "unknown"),
    (dict(shortable=False, easy_to_borrow=False), "unavailable", "denied"),
    (dict(status="CO"), "unavailable", "denied"),
])
def test_short_borrow_flags_and_capital_remain_distinct(tmp_path, changes, tag, borrow):
    pick = dict(leader(side="short"), short_evidence=evidence(**changes)["ABC"])
    table, rows = run(tmp_path, [frame(0, [pick], [("ABC", 10)]), frame(1, books=[("ABC", 9.5)])])
    row = rows["reversal", "bracket", "short"]
    agg = table["reversal"]["bracket"]["short"]
    assert row["borrow"] == borrow
    assert agg["short_evidence"]["instrument_status"] == {tag: 1}
    assert agg["short_evidence"]["hypothetical_candidates"] == 1
    assert row["capital"]["net_usd"] > 0
    assert agg["capital"]["covered_sessions"] == int(borrow == "confirmed")


def test_borrow_must_survive_to_entry_and_cannot_override_a_denial(tmp_path):
    pick = dict(leader(side="short"), short_evidence=evidence(expires_at=at(1))["ABC"])
    _, rows = run(tmp_path / "stale", [frame(0, [pick]), frame(1, books=[("ABC", 10)])])
    assert rows["reversal", "bracket", "short"]["borrow"] == "unknown"
    denial = dict(ABC=dict(shortable=False, asof=at(0).isoformat(), source="webull_sandbox_borrow_denial"))
    _, rows = run(tmp_path / "denied", [frame(0, [pick], [("ABC", 10)], borrow=denial)])
    assert rows["reversal", "bracket", "short"]["borrow"] == "denied"


def test_budget_uses_depth_once_and_reports_idle_capital(tmp_path):
    rows = [frame(0, [leader()], quotes=[rd.quote_row("ABC", 10, START, size=3)]),
            frame(1, quotes=[rd.quote_row("ABC", 10.5, at(1), size=1)]),
            frame(2, quotes=[rd.quote_row("ABC", 10.5, at(1), size=100)])]
    report, saved = run(tmp_path / "partial", rows)
    path = saved["reversal", "bracket", "long"]["capital"]
    assert path["entry_shares"] == 3 and path["exit_shares"] == 1
    baseline = report["reversal"]["bracket"]["long"]
    assert baseline["covered_sessions"] == 1 and baseline["capital"]["unresolved"] == 1
    assert not baseline["capital"]["covered_sessions"]
    report, saved = run(tmp_path / "complete", rows + [frame(3, books=[("ABC", 10.5)])])
    path = saved["reversal", "bracket", "long"]["capital"]
    assert path["exit_shares"] == 3 and path["exit_books"] == 2
    assert path["net_per_dollar"] == pytest.approx(path["net_usd"] / 100000)
    assert 0 < path["net_per_dollar"] < path["net_per_deployed_dollar"]
    baseline = report["reversal"]["bracket"]["long"]
    assert baseline["capital_by_time_et"]["09:45-10:00"] == baseline["capital"]


@pytest.mark.parametrize("side,entry,bid,ask,last,boundary,exit_price", [
    # The executable side touches the rounded stop while the last print is inside.
    ("long", 1.32, 1.30, 1.32, 1.31, "stop", 1.29),
    ("short", 10, 10.17, 10.19, 10.18, "stop", 10.25),
    # The touch reaches the target but stressed proceeds still fall just short.
    ("long", 10, 10.41, 10.42, 10.40, "target", 9.75),
    ("short", 10, 9.58, 9.59, 9.60, "target", 10.25),
    # A genuine target print also vetoes adds without inventing a limit fill.
    ("long", 10, 10.40, 10.42, 10.41, "target", 9.75),
    ("short", 10, 9.58, 9.60, 9.59, "target", 10.25),
])
def test_budget_latches_exit_boundary_without_assuming_fill(
        tmp_path, side, entry, bid, ask, last, boundary, exit_price):
    borrow = dict(ABC=dict(shortable=True, source="known_locate", asof=START.isoformat()))
    _, saved = run(tmp_path, [
        frame(0, [leader(side=side)], quotes=[rd.quote_row("ABC", entry, START, size=1530)], borrow=borrow),
        frame(1, quotes=[dict(rd.quote_row("ABC", last, at(1), size=1819), bid=bid, ask=ask)]),
        frame(2, books=[("ABC", entry)]),  # A recovery must not restart allocation.
        frame(3, books=[("ABC", exit_price)]),
    ])
    row = saved["reversal", "bracket", side]
    capital = row["capital"]
    assert capital["entry_chunks"] == 1 and capital["entry_shares"] == capital["exit_shares"] == 1530
    assert capital["allocation_halt"] == boundary
    assert row["exit"] == capital["exit"] == "stop" and row["exit_time"] == at(3).isoformat()
    assert capital["net_usd"] == pytest.approx(1530 * row["net_per_share"])


@pytest.mark.parametrize("side,target,stop", [("long", 10.41, 9.75), ("short", 9.59, 10.25)])
def test_budget_accepts_only_observed_trade_prints_for_target_halt(tmp_path, side, target, stop):
    borrow = dict(ABC=dict(shortable=True, source="known_locate", asof=START.isoformat()))
    trade = dict(symbol="ABC", price=target, volume=10, asof=at(1).isoformat())
    for synthetic, expected in ((True, 2), (False, 1)):
        _, saved = run(tmp_path / str(synthetic), [
            frame(0, [leader(side=side)], quotes=[rd.quote_row("ABC", 10, START, size=3)], borrow=borrow),
            frame(1, trades=[dict(trade, synthetic=synthetic)]),
            frame(2, quotes=[rd.quote_row("ABC", 10, at(2), size=4)]),
            frame(3, books=[("ABC", stop)]),
        ])
        capital = saved["reversal", "bracket", side]["capital"]
        assert capital["entry_chunks"] == expected and capital["exit"] == "stop"


def test_budget_ignores_midpoint_and_respects_earliest_stop_across_slices(tmp_path):
    _, saved = run(tmp_path, [
        frame(0, [leader()], quotes=[rd.quote_row("ABC", 10, START, size=3)]),
        # Midpoint equals the first target, while the executable bid is below it.
        frame(1, quotes=[dict(rd.quote_row("ABC", 10.41, at(1), spread=.04, size=4),
                              reference_price_basis=WEBULL_DEPTH_BASIS)]),
        # Bid touches only the second chunk's stop, rounded up from 10.43 * 1.0002 * .98.
        frame(2, quotes=[rd.quote_row("ABC", 10.24, at(2), spread=.02, size=5)]),
        frame(3, books=[("ABC", 9.75)]),
    ])
    capital = saved["reversal", "bracket", "long"]["capital"]
    assert (capital["entry_chunks"], capital["entry_shares"], capital["exit_shares"]) == (2, 7, 7)
    assert capital["allocation_halt"] == capital["exit"] == "stop"


def test_budget_guard_applies_to_each_delay_and_preserves_unbracketed_control(tmp_path):
    ranked = dict(leader(), evidence=dict(side_rank=1, joint_rank=1))
    _, saved = run(tmp_path, [
        frame(0, [ranked, leader(strategy="paradox")], quotes=[rd.quote_row("ABC", 10, START, size=3)]),
        *(frame(t, quotes=[rd.quote_row("ABC", 10, at(t), size=n)]) for t, n in ((5, 4), (15, 5), (30, 6))),
        frame(31, quotes=[rd.quote_row("ABC", 9.82, at(31), spread=.02, size=7)]),
        frame(32, books=[("ABC", 9.75)]),
    ])
    base = saved["reversal", "bracket", "long"]
    assert base["capital"]["entry_shares"] == 18
    for delay, shares in (("5", 15), ("15", 11), ("30", 6)):
        path = base["entry_delays"][delay]["capital"]
        assert path["allocation_halt"] == "stop" and path["entry_shares"] == path["exit_shares"] == shares
    control = saved["paradox", "close_only", "long"]["capital"]
    assert control["allocation_halt"] is None and control["entry_shares"] > 18


def test_post_entry_decisions_never_join_primary_or_form_false_pairs(tmp_path):
    rows = [frame(0, [leader()], [("ABC", 10)]), frame(1, books=[("ABC", 10.5)]),
            frame(900, [leader()], [("ABC", 10)], post_entry=True), frame(901, books=[("ABC", 9.6)])]
    rd.write_lines(tmp_path / "data" / "fallback", DAY, rows)
    report = study.build(tmp_path / "root", tmp_path / "data", CLOSE)
    assert "after_10" not in report["strategies"]["reversal"]
    late = report["post_entry_strategies"]["reversal"]["after_10"]["long"]
    assert late["post_entry_scans"] == 1 and late["capital"]["paired_sessions"] == 0
    assert late["capital"]["mean_net_usd"] < 0


def test_indexed_short_counts_are_order_specific_and_do_not_change_borrow(tmp_path):
    raw = rd.write_lines(tmp_path / "data", DAY, [frame(0)])
    index = tmp_path / "recorded" / "index.json"
    index.parent.mkdir()
    entry = dict(raw_size=raw.stat().st_size, raw_mtime_ns=raw.stat().st_mtime_ns,
                 short_fills={"private-token": dict(quantity=7, prior_fills=[dict(quantity=3)])})
    index.write_text(json.dumps(dict(days={str(DAY): entry})))
    result = be.report(tmp_path, tmp_path / "data", CLOSE, [dict(side="short", cohort="forward", borrow="unknown")])
    assert result["actual_short_orders"] == result["actual_short_sessions"] == 1
    assert result["actual_short_shares"] == 7 and result["opening"]["unknown"] == 1
    assert not result["opening"]["with_borrow_evidence"] and "private-token" not in json.dumps(result)
    raw.write_text("changed")
    assert be.report(tmp_path, tmp_path / "data", CLOSE, [])["excluded_index_days"] == 1
