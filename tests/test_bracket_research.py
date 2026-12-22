"""Counterfactual bracket comparisons must never change orders or count a touch as a fill."""
from datetime import date, timedelta
from decimal import Decimal
import json

import pytest
import recorded_days as rd

from god_help_tradebot import adaptive_capture, bracket_research as study
from god_help_tradebot.backtest import ExecutionStress, load_timeline, run_backtest
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.paper import Quote
from god_help_tradebot.schedule import get_trading_session

DAY = date(2026, 12, 9)
SESSION = get_trading_session(DAY)
OPEN = SESSION.market_open
CONFIG = regular_session_strategy(BotConfig())


def _comparison():
    return study.Comparison(CONFIG, ExecutionStress())


def _book(comparison, seconds, price, depth=100, *, start=OPEN, stamp=None, flags=None, last=None):
    now = start + timedelta(seconds=seconds)
    value = Decimal(str(price))
    quote = Quote("XYZ", value, value, Decimal(str(last)) if last else value, Decimal(depth), Decimal(depth),
                  asof=stamp or now)
    comparison.observe(now, quote, flags or {})


def _fill(comparison, seconds=0, quantity=10, price="10", tier="main", side="long", start=OPEN):
    comparison.fill(start + timedelta(seconds=seconds), "XYZ", side, tier, quantity, Decimal(price))


@pytest.mark.parametrize("tier,side,second,stop,avg_stop,limit,avg_limit,cross,recovery", [
    ("main", "long", "9", "9.00", "8.55", "11.70", "12.35", 8.9, 12.5),
    ("main", "short", "11", "11.00", "11.55", "7.70", "7.35", 11.1, 7),
    ("fallback", "long", "9.8", "9.80", "9.71", "10.20", "10.30", 9.78, 10.4),
    ("fallback", "short", "10.2", "10.20", "10.30", "9.79", "9.69", 10.21, 9.6)
])
def test_anchor_contrast_uses_identical_prices_receipt_clocks_and_costs(
        tier, side, second, stop, avg_stop, limit, avg_limit, cross, recovery):
    comparison = _comparison()
    _fill(comparison, tier=tier, side=side)
    _fill(comparison, 1, 10, second, tier, side)
    _book(comparison, 2, cross)
    _book(comparison, 3, cross)
    _book(comparison, 4, recovery, 14)
    incomplete, = comparison.report()["recent"]
    assert incomplete["position"]["exit_shares"] == 14
    assert incomplete["reason"] == "incomplete_exit" and not incomplete["paired"]
    assert "net_pct" not in incomplete["position"] and incomplete["delta_pp"] is None
    _book(comparison, 6, recovery, 6)
    report = comparison.report()
    row, = report["recent"]
    assert report["sessions"] == report["pairs"] == report["by_tier"][tier + "_" + side]["paired"] == 1
    assert not report["promotion_eligible"] and not row["promotion_eligible"] and row["paired"]
    chunk, position = row["chunk"], row["position"]
    assert (chunk["stop"], chunk["target"], chunk["trigger"]) == (stop, limit, "stop")
    assert (position["stop"], position["target"], position["trigger"]) == (avg_stop, avg_limit, "target")
    assert chunk["exit_shares"] == position["exit_shares"] == 20
    assert chunk["resting_fill"] == 10 and position["resting_fill"] == 14
    assert row["delta_pp"] > 0 and row["delta_pp"] == pytest.approx(position["net_pct"] - chunk["net_pct"])
    sign = -1 if side == "short" else 1
    basis = float(row["basis"])
    expected = 100 * ((recovery * (1 - sign * .0002) - basis) * sign - .01) / basis
    assert position["net_pct"] == pytest.approx(expected)
    assert position["gross_target_met"] and not chunk["gross_target_met"]


def test_uneven_priced_chunks_explain_a_shallower_loss_without_moving_any_live_leg():
    comparison = _comparison()
    for idx, price in enumerate(("2.10", "2.07", "2.06", "2.01")):
        _fill(comparison, idx, 99999 - idx, price)
    _book(comparison, 4, 1.89)
    _book(comparison, 5, 1.92, 500000)
    report = comparison.report()
    row, = report["recent"]
    assert row["shares"] == 399990
    assert Decimal(row["basis"]) == sum(Decimal(p) * (99999 - i)
                                       for i, p in enumerate(("2.10", "2.07", "2.06", "2.01"))) / 399990
    assert (row["chunk"]["stop"], row["chunk"]["target"]) == ("1.89", "2.62")
    assert (row["position"]["stop"], row["position"]["target"]) == ("1.86", "2.68")
    assert -7 < row["chunk"]["gross_pct"] < -6
    assert row["position"]["trigger"] is None and row["reason"] == "incomplete_path"
    assert report["pairs"] == 0 and report["by_tier"]["main_long"]["mean_delta_pp"] is None


def test_first_trigger_is_irrevocable_and_later_entries_are_incompatible():
    comparison = _comparison()
    _fill(comparison)
    _book(comparison, 1, 9)
    _fill(comparison, 2, price="8.5")
    _book(comparison, 3, 14)
    row, = comparison.report()["recent"]
    assert row["reason"] == "entry_after_trigger" and row["fills"] == 1
    assert row["position"]["stop"] == "9.00" and row["position"]["trigger"] == "stop"


@pytest.mark.parametrize("failure", ["book_gap", "conflicting_books", "out_of_order", "interrupted",
                                      "delayed_book", "truncated_entries"])
def test_invalid_paths_never_count_as_pairs(failure):
    c = _comparison()
    _fill(c)
    _fill(c, 1, price="9.9")
    _book(c, 3, 11)
    if failure == "book_gap":
        _book(c, 34, 9)
    elif failure == "conflicting_books":
        _book(c, 3, 14)
    elif failure == "out_of_order":
        _book(c, 4, 14, stamp=OPEN + timedelta(seconds=2))
    elif failure == "interrupted":
        c.check_step(OPEN + timedelta(seconds=4), {"provider_gaps": ["XYZ"]}, False)
    elif failure == "delayed_book":
        _book(c, 4, 14, flags={"delayed": True})
    _book(c, 5, 14)
    _book(c, 6, 14)
    row, = c.report({DAY.isoformat(): {"truncated": failure == "truncated_entries"}})["recent"]
    assert row["reason"] == failure and not row["paired"]


def test_price_crossing_is_distinct_from_full_quantity_or_realized_target():
    c = _comparison()
    _fill(c)
    _book(c, 1, 14, stamp=OPEN)  # book already available at fill
    _book(c, 2, 13, last=14)  # not executable through slippage
    assert not c.report()["recent"][0]["chunk"]["trigger"]
    _book(c, 3, 14, 2)
    _book(c, 4, 14, 2, stamp=OPEN + timedelta(seconds=3))
    _book(c, 5, 11, 3)
    _book(c, 6, 11, 3, stamp=OPEN + timedelta(seconds=5))
    assert c.report()["recent"][0]["position"]["exit_shares"] == 5
    _book(c, 7, 10, 5)
    result = c.report()
    assert not result["pairs"] and result["by_tier"]["main_long"]["identical"] == 1
    arm = result["recent"][0]["position"]
    assert arm["trigger"] == "target" and not arm["gross_target_met"]
    assert arm["resting_fill"] == 2 and 10 < arm["net_pct"] < 11


@pytest.mark.parametrize("day", [DAY, date(2026, 11, 27)])
def test_only_a_new_post_cutoff_book_can_liquidate_on_schedule(day):
    c = _comparison()
    session = get_trading_session(day)
    start = session.exit_time - timedelta(seconds=20)
    _fill(c, start=start)
    _book(c, 20, 14, start=start, stamp=start + timedelta(seconds=15))
    assert c.report()["recent"][0]["position"]["trigger"] is None
    _book(c, 21, 10, start=start)
    row, = c.report()["recent"]
    assert row["chunk"]["trigger_at"] == session.exit_time.isoformat()
    assert row["position"]["trigger"] == "closing_minute" and not row["reason"]


def _paper(tmp_path, tier, side):
    start = OPEN + timedelta(minutes=20 if tier == "fallback" else 0)
    short = side == "short"
    fallback = tier == "fallback"
    journal, data, root = tmp_path / "equity_performance.orders.log", tmp_path / "data", tmp_path / "research"
    events = []
    for offset, event, qty, price in [(0, "intent", 0, None), (1, "accepted", 0, None), (2, "partial", 10, "10"),
                                     (4, "filled", 20, "10.1" if short else "9.9")]:
        events.append(dict(at=(start + timedelta(seconds=offset)).isoformat(), role="ENTRY", event=event, symbol="XYZ",
                           client_order_id="entry", side="SHORT" if short else "BUY", quantity=20,
                           filled_quantity=qty, fill_price=price, fallback=fallback))
    close = (start + timedelta(seconds=6)).isoformat()
    events.append(dict(at=close, role="PROTECTION", event="filled", symbol="XYZ", client_order_id="leg",
                       side="BUY" if short else "SELL", quantity=20, filled_quantity=20, fill_price="10"))
    journal.write_text("".join(json.dumps(r)+"\n" for r in events))
    gross = 100 * ((1 - 10 / 10.1) if short else (10 / 9.9 - 1))
    campaign = dict(opened_at=events[2]["at"], closed_at=close, symbol="XYZ", side=side, tier=tier,
                    realized_pct=gross, trigger="stop", partial=False, promotion_eligible=False)

    def frame(offset, price):
        when = start + timedelta(seconds=offset)
        return dict(time=when.isoformat(), quotes=[rd.quote_row("XYZ", price, when)])

    rd.write_lines(data, DAY, [frame(3, 10), frame(5, (10.21 if short else 9.79)
                                  if fallback else (11.01 if short else 8.99)), frame(6, 10)])
    # Counterfactual position can outlast the original paper exit.
    extra = [dict(frame(sec, 6 if short else 14), event="book", source=adaptive_capture.SOURCES[0],
                  rules=adaptive_capture.RULES, promotion_eligible=False) for sec in (7, 8)]
    path = rd.write_lines(data / "learning", DAY, extra)
    return dict(root=root, data=data, now=SESSION.market_close + timedelta(hours=1),
                campaigns={DAY.isoformat(): campaign}), journal, path


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_paper_receipts_join_auxiliary_after_close_without_journal_or_promotion_writes(tmp_path, tier, side):
    kwargs, journal, extra = _paper(tmp_path, tier, side)
    original = journal.read_bytes()
    assert study.shadow(**kwargs, deadline=0)["pending_days"] == [DAY.isoformat()]
    assert study.shadow(**dict(kwargs, now=SESSION.market_close))["sessions"] == 0
    report = study.shadow(**kwargs)
    assert report["source"] == "paper_shadow" and report["pairs"] == 1 and not report["promotion_eligible"]
    row, = report["recent"]
    assert row["chunk"]["trigger"] == "stop" and row["position"]["trigger"] == "target"
    assert row["position"]["closed_at"] > kwargs["campaigns"][DAY.isoformat()]["closed_at"]
    assert row["fills"] == 2 and row["shares"] == 20 and row["books"] == 4
    assert row["paper_trigger"] == "stop" and row["paper_gross_pct"] == kwargs["campaigns"][DAY.isoformat()]["realized_pct"]
    assert study.shadow(**kwargs) == report and journal.read_bytes() == original
    assert list(kwargs["root"].rglob("*.json")) == [
        kwargs["root"] / "shadow" / "bracket-research" / f"{DAY}.json"]
    # Changes to the observations must invalidate the estimate.
    extra.write_text("")
    revised = study.shadow(**kwargs)
    assert revised["pairs"] == 0 and revised["recent"][0]["reason"] == "incomplete_path"


@pytest.mark.parametrize("damage", ["changed_exit", "changed_tier", "unpaired_receipt", "duplicate_event", "gap"])
def test_unverified_or_conflicting_paper_evidence_is_excluded(tmp_path, damage):
    kwargs, journal, extra = _paper(tmp_path, "main", "long")
    rows = list(map(json.loads, journal.read_text().splitlines()))
    if damage == "changed_exit":
        rows[-1]["fill_price"] = "12"
    elif damage == "changed_tier":
        kwargs["campaigns"][DAY.isoformat()]["tier"] = "fallback"
    elif damage == "unpaired_receipt":
        rows.pop(0)
    elif damage == "duplicate_event":
        rows.append(rows[-2])
    else:
        from god_help_tradebot.capture_audit import writer_boundary
        writer_boundary(kwargs["data"], OPEN + timedelta(seconds=7), "gap", ["XYZ"])
    journal.write_text("".join(json.dumps(r)+"\n" for r in rows))
    result = study.shadow(**kwargs)
    assert not result["pairs"]
    assert result["recent"][0]["reason"] == ("recorder_gap" if damage == "gap" else "unverified_receipts")


@pytest.mark.parametrize("tier,side", [("main", "long"), ("main", "short"),
                                       ("fallback", "long"), ("fallback", "short")])
@pytest.mark.parametrize("kind", ["harmless", "stop", "target", "conflict", "reversed_stream", "gap"])
def test_independent_feed_latency_cannot_hide_a_trigger_or_buy_exit_depth(tier, side, kind):
    trial = study._Trial(OPEN, "XYZ", side, tier, CONFIG, ExecutionStress())
    trial.fill(OPEN, 100, Decimal(10))
    sign = 1 if side == "long" else -1
    trial.fill(OPEN + timedelta(seconds=1), 100, Decimal(10) - sign * Decimal(".2"))

    def receive(source, seconds, asof, price=10):
        quote = Quote("XYZ", *(Decimal(str(price)),) * 3, Decimal(100), Decimal(100),
                      asof=OPEN + timedelta(seconds=asof))
        trial.observe(OPEN + timedelta(seconds=seconds), quote, source=source)

    receive("primary", 2, 2)
    receive("learning", 4, 4)
    if kind == "reversed_stream":
        receive("learning", 4.2, 3.8)
    else:
        price = 10 - 2*sign if kind == "stop" else 10 + 4*sign if kind == "target" else 10
        receive("primary", 4.2, 3.8, price)
    if kind in ("stop", "target", "reversed_stream"):
        assert trial.reason == "out_of_order"
    elif kind == "conflict":
        receive("main", 4.3, 3.8, 10.01)
        assert trial.reason == "conflicting_books"
    elif kind == "gap":
        receive("main", 34.1, 34)
        assert trial.reason == "book_gap"
    else:
        receive("main", 4.3, 3.8)
        assert trial.late_non_crossing == 1 and trial.books == 2
        assert trial.last_receipt == OPEN + timedelta(seconds=4)
        receive("primary", 5, 5, 10-2*sign)
        assert trial.chunks.sold == 100
        receive("learning", 5.2, 4.9)
        assert trial.reason == "out_of_order" and trial.chunks.sold == 100
    assert not trial.result()["paired"]


def test_overlap_after_stop_has_a_distinct_exclusion_and_no_inferred_fill_order(tmp_path):
    kwargs, journal, _ = _paper(tmp_path, "fallback", "long")
    rows = list(map(json.loads, journal.read_text().splitlines()))
    early = dict(rows[-1], at=(OPEN + timedelta(minutes=20, seconds=3)).isoformat(),
                 quantity=10, filled_quantity=10, client_order_id="early")
    rows.insert(3, early)
    journal.write_text("".join(json.dumps(row)+"\n" for row in rows))
    result = study.shadow(**kwargs)
    assert not result["pairs"]
    assert result["recent"][0]["reason"] == "entry_receipt_after_exit_receipt"


def test_execution_replay_preserves_original_monitor_results(tmp_path):
    from test_exits import recorded_hold
    recorded_hold(tmp_path, DAY)
    result = run_backtest(load_timeline(tmp_path / f"{DAY}.jsonl"))
    assert result.total_trades == result.wins == 1 and not result.open_exposure
    comparison = result.bracket_research
    assert comparison["source"] == "execution_replay" and not comparison["promotion_eligible"]
    row, = comparison["recent"]
    assert row["shares"] == result.trades[0].quantity and row["chunk"]["trigger"] == "target"
    assert row["position"] == row["chunk"] and not comparison["pairs"]
    assert comparison["by_tier"]["main_long"]["identical"] == 1


def test_measured_resting_leg_and_residual_exit_match_the_execution_broker(tmp_path):
    from test_exits import recorded_hold
    recorded_hold(tmp_path, DAY)
    timeline = load_timeline(tmp_path / f"{DAY}.jsonl")
    for step in timeline:
        price = {"09:30:10": 9.8, "09:35:10": 12.8}.get(step["time"][11:19])
        if price:
            for quote in step["quotes"]:
                quote.update(bid=price, ask=price, last=price)
    result = run_backtest(timeline)
    actual, = result.trades
    row, = result.bracket_research["recent"]
    assert row["paired"] and row["chunk"]["resting_fill"] == 196
    assert row["position"]["resting_fill"] == actual.quantity
    assert row["chunk"]["closed_at"] < row["position"]["trigger_at"]
    assert row["chunk"]["gross_pct"] == pytest.approx(float(100 * (actual.exit_price / actual.entry_price - 1)))
    assert not row["chunk"]["gross_target_met"] and row["position"]["gross_target_met"]
    assert not result.open_exposure and not row["promotion_eligible"]
