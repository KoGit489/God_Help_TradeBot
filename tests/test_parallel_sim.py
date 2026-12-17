"""Parallel paper paths must retain distinct observation, receipt and replay clocks."""
from datetime import date, timedelta
from decimal import Decimal
import json

import pytest
import recorded_days as rd

from god_help_tradebot import shadow_replay as replay
from god_help_tradebot import shadow_sim as sim
from god_help_tradebot import tick_history as th

DAY = date(2025, 11, 28)  # early close
BELL = rd.at(DAY, "09:30:00")
CLOSE = rd.at(DAY, "13:00:00")


def at(seconds):
    return BELL + timedelta(seconds=seconds)


def pick(symbol="ABC", side="long", **extras):
    return {"symbol": symbol, "side": side, "time": BELL.isoformat(), **extras}


def quote(seconds, bid=10, ask=None, symbol="ABC", **extras):
    return {"type": "quote", "symbol": symbol, "time": at(seconds), "bid": bid, "ask": bid if ask is None else ask,
            "bid_volume": 1, "ask_volume": 1, **extras}


def trade(seconds, price, **extras):
    return {"type": "trade", "symbol": "ABC", "time": at(seconds), "price": price, "volume": 1, **extras}


def run(events, *, side="long", asof=CLOSE):
    result, = sim.simulate([pick(side=side)], events, asof, source="test")
    assert not result["promotion_eligible"]
    return result


@pytest.mark.parametrize("side,entry,touch,move,fill,target,stop", [
    ("long", quote(0, 9.99, 10), quote(1, 13.01, 13.5), quote(2, 14), "10.002", "13.01", "9.01"),
    ("short", quote(0, 10, 10.01), quote(1, 6.5, 6.99), quote(2, 6), "9.998", "6.99", "10.99"),
])
def test_crosses_correct_side_with_slippage_rounding_and_both_fees(side, entry, touch, move, fill, target, stop):
    # Crossing the exact trigger before costs is insufficient for a target.
    result = run([entry, touch, move], side=side)
    assert result["status"] == "closed" and result["exit"] == "target"
    assert result["exit_time"] == at(2).isoformat()
    assert Decimal(result["entry"]) == Decimal(fill)
    assert result["exit_price"] == result["target"] == target and result["stop"] == stop
    assert result["net_per_share"] == pytest.approx(abs(float(target)-float(fill)) - .01)
    assert not result["path_gap"] and result["books"] == 3


@pytest.mark.parametrize("side,hit,rebound", [("long", 9, 10.5), ("short", 11, 9.5)])
def test_print_latches_stop_and_waits_for_book_after_receipt(side, hit, rebound):
    events = [quote(0), trade(5, hit, asof=at(3)), quote(6, 10, asof=at(4))]
    missing = run(events, side=side, asof=at(7))
    assert missing["stop_pending"] and missing["status"] == "open"
    result = run(events + [quote(8, rebound)], side=side)
    assert result["exit_time"] == at(8).isoformat()
    assert result["exit"] == "stop" and not result["stop_pending"]
    assert float(result["exit_price"]) == pytest.approx(rebound * (.9998 if side == "long" else 1.0002))


def test_replay_discards_prior_outcomes_and_never_joins_future_books():
    first = run([quote(0), quote(1, 15)])
    assert first["exit"] == "target"
    replayed, = sim.simulate([first], [quote(-1), quote(1), quote(3, 8), quote(4, 16)], at(2), source="new")
    assert replayed["source"] == "new" and replayed["status"] == "open"
    assert replayed["entry_time"] == at(1).isoformat()
    assert not {"exit", "exit_price", "exit_time", "net_per_share"} & replayed.keys()
    assert not sim.simulate([pick(time=at(5).isoformat())], [], at(4), source="new")


@pytest.mark.parametrize("book", [
    quote(-1), quote(180), quote(0, ask=9), quote(0, bid_volume=0), quote(0, 20.01),
    quote(0, asof=at(1)), quote(32, asof=at(1)), quote(1, synthetic=True),
    quote(1, inferred=True), quote(1, available_at=at(2).isoformat()), quote(1, symbol="OTHER"),
])
def test_bad_quote_or_late_entry_cannot_open(book):
    result = run([book])
    assert result["status"] == "no_entry_book" and "entry" not in result


def test_missing_closing_book_and_trailing_gap_are_visible():
    assert run([], asof=at(5))["status"] == "waiting"
    assert not run([quote(1)], asof=at(29))["path_gap"]
    for events in ([quote(1)], [quote(1), trade(10, 8)], [quote(1), quote((CLOSE-BELL).total_seconds(), 11)]):
        result = run(events)
        assert result["path_gap"] and result["status"] == "unresolved" and "exit" not in result


def test_early_close_beats_the_target_and_reuses_no_duplicate_book():
    end = (CLOSE - BELL).total_seconds() - 60
    result = run([quote(0), quote(1), quote(2, 15, asof=at(1)), quote(end, 15)])
    assert result["books"] == 3 and result["path_gap"]
    assert result["exit"] == "closing_minute" and result["exit_time"] == rd.at(DAY, "12:59:00").isoformat()


@pytest.mark.parametrize("allowed,expiry,expected", [(True, 3, "confirmed"), (False, 3, "denied"), (True, 1, "unknown")])
def test_hypothetical_short_cannot_hide_missing_or_denied_borrow(allowed, expiry, expected):
    borrow = dict(symbol="ABC", type="borrow", time=at(1), asof=at(1), expires_at=at(expiry),
                  source="borrow_fixture", shortable=allowed)
    result = run([borrow, quote(2), {**borrow, "time": at(3), "shortable": True}], side="short")
    assert result["borrow"] == expected
    assert replay.metrics([result])["short"]["unverified_borrow"] == int(expected != "confirmed")


def test_sip_file_pair_replays_both_directions_without_trading_authority(tmp_path):
    q, t = tmp_path / "q", tmp_path / "t"
    start = dict(t="2025-11-28T14:30:00Z", bp=10, ap=10, bs=100, c=["R"], z="C", **{"as": 200})
    last = dict(start, t="2025-11-28T14:30:10Z", bp=13.5, ap=13.51)
    tick = dict(t="2025-11-28T14:30:06Z", p=11.01, s=10, c=["@"], z="C")
    q.write_text(json.dumps(dict(symbol="ABC", quotes=[start, last], next_page_token=None)))
    t.write_text(json.dumps(dict(symbol="ABC", trades=[tick], next_page_token=None)))
    imported = th.import_files(tmp_path, DAY, "ABC", q, t)
    assert imported["status"] == "complete"
    pairs = [pick(), pick(side="short")]
    up, down = sim.simulate(pairs, th.events(tmp_path, DAY, "ABC"), CLOSE, source=imported["source"])
    assert up["exit"] == "target" and down["exit"] == "stop"
    assert up["trades"] == down["trades"] == 1
    assert down["borrow"] == "unknown"
    assert all(r["source"] == "alpaca_file_unverified" and not r["promotion_eligible"] for r in (up, down))
    assert replay.metrics([up, down])["distinct_sessions"] == 1
    with pytest.raises(ValueError, match="duplicate"):
        sim.simulate([pick(), pick()], [], CLOSE, source="test")


def test_legacy_reconstruction_freezes_sessions_before_books_and_tracks_missing_candidates(tmp_path):
    up = rd.snapshot_row("UP", 10, 300_000, DAY)
    down = dict(up, symbol="DOWN", change_percent=-3, day_low=10)
    rows = [
        {"time": at(-61).isoformat(), "snapshots": [dict(up, symbol="OLD")]},
        {"time": at(-10).isoformat(), "snapshots": [up, down]},
        {"time": at(1).isoformat(), "snapshots": [up], "quotes": [rd.quote_row("UP", 10, at(1))]},
        {"time": at(5).isoformat(), "quotes": [rd.quote_row("UP", 14, at(5))]},
        {"time": at(180).isoformat(), "snapshots": [dict(up, symbol="LATE")]},
    ]
    path = rd.write_lines(tmp_path, DAY, rows)
    original = path.read_bytes()
    result = replay.replay(tmp_path, DAY, CLOSE)
    assert path.read_bytes() == original
    assert not result["promotion_eligible"] and not result["delayed"]
    by_side = {r["side"]: r for r in result["rows"]}
    assert all(r["cohort"] == "archived_scan" for r in by_side.values())
    assert by_side["long"]["observed_at"] == at(-10).isoformat() and by_side["long"]["exit"] == "target"
    assert by_side["short"]["status"] == "no_entry_book"
    metrics = replay.metrics(result["rows"])
    assert metrics["short"]["missing_books"] == metrics["long"]["closed"] == metrics["distinct_sessions"] == 1


def test_forward_sidecar_is_distinct_from_delayed_reconstruction(tmp_path):
    # A delayed book can only affect the separate reconstructed path.
    shadow = tmp_path / "shadow"
    roster = pick(snapshot=rd.snapshot_row("ABC", 10, 300_000, DAY), observed_at=at(-1).isoformat(),
                  reach_ready=True, watched=True, promotion_eligible=False, delayed=False)
    row = dict(time=at(1).isoformat(), source="webull_sandbox_stream", quotes=[rd.quote_row("ABC", 10, at(1))],
               delayed=False, promotion_eligible=False)
    rd.write_lines(shadow, DAY, [roster, row])
    late = [dict(row, time=at(900+n).isoformat(), delayed=True, quotes=[rd.quote_row("ABC", p, at(n))])
            for n, p in [(1, 10), (10, 14)]]
    rd.write_lines(shadow / "delayed", DAY, late)
    early = replay.replay(tmp_path, DAY, at(899))
    assert not early["delayed"] or all(r["books"] == 0 for r in early["delayed"])
    report = replay.replay(tmp_path, DAY, CLOSE)
    assert report["delayed"][0]["exit"] == "target"
    live, = report["rows"]
    assert live["cohort"] == "forward" and live["status"] == "unresolved"
    rd.write_lines(shadow, DAY, [dict(roster, observed_at=at(1).isoformat())])
    with pytest.raises(ValueError, match="candidate"):
        replay.replay(tmp_path, DAY, CLOSE)


def test_quote_requests_rotate_by_session_and_side_independent_of_outcome():
    next_day = rd.at(date(2025, 12, 1), "09:30:00").isoformat()
    candidates = [pick("A", rank=1), pick("B", rank=2), pick("C", time=next_day),
                  pick("D", "short"), pick("E", "short", time=next_day)]
    plan = replay.requests(candidates)
    assert [row["symbol"] for row in plan] == ["A", "D", "C", "E", "B"]
    assert replay.requests([dict(r, status="closed", exit="stop", net_per_share=-10) for r in reversed(candidates)]) == plan
    assert len(replay.requests([pick(), pick(side="short")])) == 1
