"""Multi-order execution evidence must never be inferred from one successful entry."""
from datetime import date
import json

import pytest

from god_help_tradebot.backtest import ExecutionStress, load_timeline, run_backtest, run_research_backtest
from god_help_tradebot.decision_trace import DecisionTrace
from god_help_tradebot.validation_health import execution_fit
from test_ranking_allocation import config, moment, recording


DAY = moment(0).date().isoformat()


def replay(steps, tmp_path):
    return run_research_backtest(steps, config("fallback", 0), tmp_path / "replay",
                                 ExecutionStress(slippage_bps=0, fee_per_share=0),
                                 starting_cash=10_180, recorded=True)


def test_fallback_tier_and_followup_recorded_in_both_replays(tmp_path):
    data = tmp_path / "data"
    result = replay(recording(data), tmp_path)
    offline = run_backtest(load_timeline(next(data.glob("*.jsonl"))), config("fallback", 0),
                           starting_cash=10_180)
    assert result["allocation_by_day"] == offline.allocation_by_day
    day = result["allocation_by_day"][DAY]
    assert day["audit"] == dict(checked=2, entries=1, matched=2, quantity_differences=0, missing=0, gaps=0)
    assert result["first_entries"][DAY] == day["attempts"][0]
    assert [(r["fallback"], r["residual"], r["filled_quantity"], r["displayed"], r["event"])
            for r in day["attempts"]] == [(True, False, 980, 100_000, "filled"),
                                           (True, True, 19, 100_000, "filled")]
    assert not day["truncated"]
    assert day["modeled_budget_fraction"] == pytest.approx(.999)


@pytest.mark.parametrize("boundary", ["held", "allocation", "submit", "clear"])
def test_deep_budget_shallow_book_and_no_additions_at_rounded_stop(tmp_path, boundary):
    steps = recording(tmp_path / "data")
    # The first order pays 10.18. Its 2% stop rounds up to 9.98.
    # A genuine last print still at 10.18 cannot disprove a bid at the stop.
    for row, size in ((steps[2], 1530), (steps[4], 1819)):
        trace = row["decision_trace"]
        trace["entry"]["quantity"] = size
        trace["sizing"] = dict(displayed=size, sent=size)
        trace["stages"][-1]["book"]["ask_volume"] = row["quotes"][0]["ask_volume"] = str(size)
    steps.pop(6)
    if boundary == "held":
        steps[3]["quotes"][0]["bid"] = 9.98
        steps.pop(4)  # A held book alone can stop the campaign, with no further decision recorded.
    elif boundary == "allocation":
        steps[4]["decision_trace"]["stages"][0]["book"]["bid"] = 9.98
    else:
        bid = 9.98 if boundary == "submit" else 9.99
        steps[4]["decision_trace"]["stages"][-1]["book"]["bid"] = steps[4]["quotes"][0]["bid"] = bid
    result = run_research_backtest(steps, config("fallback", 0), tmp_path / "replay",
                                   ExecutionStress(slippage_bps=0, fee_per_share=0),
                                   starting_cash=500_000, recorded=True)
    assert not result["open_exposure"] and not result["errors"] and result["trades"] == 1
    day = result["allocation_by_day"][DAY]
    expected = [1530, 1819] if boundary == "clear" else [1530]
    assert [a["filled_quantity"] for a in day["attempts"]] == expected
    assert all(a["planned_quantity"] > a["displayed"] == a["quantity"] for a in day["attempts"])
    assert day["depth_slices"] == len(expected)
    assert day["modeled_budget_fraction"] == pytest.approx(sum(expected)*10.18 / 500_000)
    if boundary != "clear":
        assert "existing broker stop" in day["stop_reason"]
        assert day["audit"]["matched"] == 0


@pytest.mark.parametrize("side", ["BUY", "SHORT"])
@pytest.mark.parametrize("bad", [None, "wrong_side", "boolean", "zero", "sent", "exceeds"])
def test_new_depth_evidence_validated_without_requiring_rewrites_of_older_traces(tmp_path, side, bad):
    trace = recording(tmp_path)[2]["decision_trace"]
    trace["entry"]["side"] = side
    book = trace["stages"][-1]["book"]
    # Whole-share submissions floor a fractional quantity on the executable side.
    book.update(bid_volume="2000.1", ask_volume="1530.9")
    assert DecisionTrace(trace, moment(4)).gaps == 0
    size = 1530 if side == "BUY" else 2000
    trace["sizing"] = dict(sent=980, displayed=size)
    if bad == "exceeds":
        trace["entry"]["quantity"] = trace["sizing"]["sent"] = size+1
    elif bad == "sent":
        trace["sizing"]["sent"] = 981
    elif bad:
        trace["sizing"]["displayed"] = {"wrong_side": 3530-size, "boolean": True, "zero": 0}[bad]
    assert DecisionTrace(trace, moment(4)).gaps == int(bad is not None)


def journal(side="BUY", fallback=True):
    rows, predicted = [], []
    for i, (quantity, price) in enumerate(((1530, "1.32"), (1819, "1.30"))):
        initial = dict(symbol="PAPER", quantity=quantity, side=side, fallback=fallback, event="intent",
                       filled_quantity=0, at=moment(4*i).isoformat(), role="ENTRY", client_order_id=f"private-{i}")
        rows.extend([initial, dict(initial, event="accepted", at=moment(4*i+1).isoformat()),
                     dict(initial, event="partial", at=moment(4*i+2).isoformat(),
                          filled_quantity=30, fill_price=price),
                     dict(initial, event="filled", at=moment(4*i+3).isoformat(),
                          filled_quantity=quantity, fill_price=price)])
        predicted.append(dict(initial, residual=bool(i), event="filled", filled_quantity=quantity,
                              first_fill=moment(4*i+2).isoformat(), fill_price=float(price)))
    audit = dict(checked=1, matched=1, entries=1, gaps=0, missing=0, quantity_differences=0)
    return rows, dict(attempts=predicted, audit=audit, truncated=False)


def calibrate(tmp_path, rows, campaign):
    path = tmp_path / "equity_performance.orders.log"
    path.write_text("".join(json.dumps(r)+"\n" for r in rows))
    original = path.read_bytes()
    fit = execution_fit(path, {DAY: campaign["attempts"][0]}, [DAY, DAY], allocations={DAY: campaign})
    assert path.read_bytes() == original
    assert "private-" not in json.dumps(fit)
    assert not fit["promotion_eligible"] and not fit["allocations"]["promotion_eligible"]
    return fit


@pytest.mark.parametrize("side", ["BUY", "SHORT"])
@pytest.mark.parametrize("fallback", [True, False])
def test_cumulative_priced_shares_include_followups_once_and_exclude_exit_legs(tmp_path, side, fallback):
    rows, campaign = journal(side, fallback)
    rows[:0] = [dict(rows[0], client_order_id="expired"),
                dict(rows[0], client_order_id="expired", event="expired")]
    rows.extend([dict(rows[-1], role="EXIT"), dict(rows[-1], role="PROTECTION")])
    fit = calibrate(tmp_path, rows, campaign)
    assert fit["matched"] == fit["allocations"]["paired"] == 1
    pair = fit["allocations"]["by_day"][DAY]
    assert pair["paper"] == pair["replay"] == dict(attempts=2, first_filled_shares=1530,
                                                   later_filled_shares=1819, filled_shares=3349,
                                                   filled_notional_usd=4384.30, terminal=True)


@pytest.mark.parametrize("damage", ["absent", "missing_intent", "missing_receipt", "uncertain", "accepted_only", "backwards",
                                    "duplicate", "disagrees", "late", "trace_missing", "truncated", "first_only",
                                    "overlapping_orders", "canceled_predecessor"])
def test_first_fill_never_substitutes_for_verified_followups(tmp_path, damage):
    rows, campaign = journal()
    predicted = campaign["attempts"]
    if damage in ("absent", "first_only"):
        del rows[4:]
        if damage == "first_only":
            predicted.pop()
    elif damage == "missing_intent":
        del rows[4]
    elif damage == "missing_receipt":
        del rows[5]
    elif damage in ("uncertain", "accepted_only"):
        del rows[6:]
        if damage == "uncertain":
            rows[-1]["event"] = "uncertain"
    elif damage == "backwards":
        rows[-1].update(event="canceled", filled_quantity=29)
    elif damage == "overlapping_orders":
        rows[3]["at"] = rows[6]["at"]
        rows.insert(5, rows.pop(3))
    elif damage == "canceled_predecessor":
        rows[3].update(event="canceled", filled_quantity=30)
    elif damage == "duplicate":
        rows.append(rows[-1])
    elif damage == "disagrees":
        predicted[-1].update(quantity=1820, filled_quantity=1820)
    elif damage == "late":
        predicted[-1]["at"] = moment(35).isoformat()
    elif damage == "trace_missing":
        campaign["audit"]["missing"] = 1
    else:
        campaign["truncated"] = True
    fit = calibrate(tmp_path, rows, campaign)
    assert fit["allocations"]["paired"] == 0
    assert fit["allocations"]["by_day"][DAY]["comparison"] != "paired"


def test_recorded_research_and_execution_lab_recheck_journal_on_cached_replay(tmp_path):
    from god_help_tradebot.execution_lab import run_execution_lab
    from test_joint_research import BotConfig, ResearchPipeline, complete_recording, rd, regular_session_strategy
    day = date(2026, 12, 9)
    data = complete_recording(tmp_path, day)
    for older in rd.trading_days(10, before=day):
        rd.write_day(data, older)
    root = tmp_path / "research"
    strategy = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(root, data)
    pipeline.initialize(strategy)
    now = rd.at(date(2026, 12, 10), "12:00:00")
    baseline = pipeline.run(now=now)["recorded"]["execution_calibration"]
    assert baseline["allocations"]["by_day"][str(day)]["paper"] is None
    rows, _ = journal()
    path = tmp_path / "equity_performance.orders.log"
    path.write_text("".join(json.dumps(r).replace(DAY, str(day))+"\n" for r in rows))
    lab = run_execution_lab(root, data, strategy, now, lambda *args: None,
                            budget_seconds=60, starting_cash=100000)
    assert lab["work"]["cache_hits"] >= 1
    fit = lab["execution_calibration"]["allocations"]
    assert fit["by_day"][str(day)]["paper"]["filled_shares"] == 3349
    assert not fit["paired"] and not (root / "promotion.json").exists()
