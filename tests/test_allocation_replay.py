"""Multi-order execution evidence must never be inferred from one successful entry."""
from copy import deepcopy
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
    # These old decisions were capped at 1,530 and 1,819. Today's entry policy
    # submits the funded sizes and uses the later 100,000-share books to fill.
    expected = [48133, 963] if boundary == "clear" else [48133]
    assert [a["filled_quantity"] for a in day["attempts"]] == expected
    assert [a["quantity"] for a in day["attempts"]] == expected
    assert day["attempts"][0]["displayed"] == 1530
    assert day["requests_above_displayed"] == 1
    assert day["recorded_submissions"] == {"legacy_depth_capped": 1 if boundary == "held" else 2}
    assert result["decision_audit"]["quantity_differences"] == 1
    assert day["modeled_budget_fraction"] == pytest.approx(sum(expected)*10.18 / 500_000)
    if boundary != "clear":
        assert "existing broker stop" in day["stop_reason"]
        assert day["audit"]["matched"] == 0


def uncapped_recording(tmp_path):
    steps = recording(tmp_path / "data")[:4]
    trace = steps[2]["decision_trace"]
    trace["entry"]["quantity"] = 199999
    trace["sizing"] = dict(planned=199999, cap=199999, affordable=199999, sent=199999,
                           depth_capped=False, displayed=1530, distinct_adjustment=0,
                           headroom_ok=True, full_allocation=True)
    trace["stages"][-1]["book"]["ask_volume"] = steps[2]["quotes"][0]["ask_volume"] = "1530"
    steps[3]["quotes"][0]["ask_volume"] = "1530"
    return steps


@pytest.mark.parametrize("case", ["ordinary", "size", "unobserved_retry", "other", "partial_then_stop"])
def test_large_request_retries_only_on_size_refusal_and_fills_on_fresh_books(tmp_path, case):
    steps = uncapped_recording(tmp_path)
    trace = steps[2]["decision_trace"]
    if case == "size":
        # Each attempt must use its own observed book, even when retrying immediately.
        trace["stages"].insert(-1, deepcopy(trace["stages"][-1]))
        initial = trace["stages"][-2]
        initial["time"] = initial["book"]["asof"] = moment(3).isoformat()
        initial["book"]["ask_volume"] = "1000"
        trace["sizing"].update(cap=99999, sent=99999)
        trace["entry"]["quantity"] = 99999
        steps[2]["rejected_sizes"] = {"AA:BUY": 199999}
    later = deepcopy(steps[3])
    later["time"] = moment(6).isoformat()
    if case == "partial_then_stop":
        later["quotes"][0].update(asof=moment(6).isoformat(), ask_volume="1819", bid=9.98)
    steps.append(later)  # A cached book must never refill the pending order.
    stress = ExecutionStress(slippage_bps=0, fee_per_share=0, reject_every=int(case == "other"),
                             share_limit=99999 if case == "unobserved_retry" else 199999)
    result = run_research_backtest(steps, config("fallback", 0), tmp_path / "replay", stress,
                                   starting_cash=3_000_000, recorded=True)
    day = result["allocation_by_day"][DAY]
    assert not result["errors"] and day["recorded_submissions"] == {"uncapped": 1}
    attempts = day["attempts"]
    assert [r["quantity"] for r in attempts] == ([199999, 99999] if case == "size" else [199999])
    assert result["entry_requests_above_displayed"] == len(attempts)
    assert result["share_limit_retries"] == int(case in ("size", "unobserved_retry"))
    if case in ("ordinary", "size"):
        raw = load_timeline(next((tmp_path / "data").glob("*.jsonl")))[:7]
        raw[5].update(decision_trace=trace, quotes=steps[2]["quotes"],
                      rejected_sizes=steps[2].get("rejected_sizes", {}))
        raw[6]["quotes"] = steps[3]["quotes"]
        standalone = run_backtest(raw, config("fallback", 0), starting_cash=3_000_000)
        assert standalone.open_exposure and standalone.allocation_by_day[DAY] == day
    if case == "size":
        assert attempts[0]["size_rejection"] == "recorded" and attempts[0]["displayed"] == 1000
        assert attempts[0]["event"] == "rejected" and not attempts[0]["filled_quantity"]
    if case == "unobserved_retry":
        assert attempts[0]["size_rejection"] == "stress" and result["decision_audit"]["gaps"]
    if case in ("other", "unobserved_retry"):
        assert attempts[0]["event"] == "rejected" and not result["fill_events"]
        return
    assert attempts[-1]["displayed"] == 1530
    assert result["open_exposure"] and not result["decision_audit"]["gaps"]
    assert result["entry_limits"]["fallback"] == {"submitted": 1, "any_fill": 1, "fully_filled": 0}
    if case == "partial_then_stop":
        assert attempts[-1]["event"] == "canceled" and attempts[-1]["filled_quantity"] == 3349
        assert "existing broker stop" in day["stop_reason"]
    else:
        assert attempts[-1]["event"] == "partial" and attempts[-1]["filled_quantity"] == 1530


@pytest.mark.parametrize("field,value", [
    ("depth_capped", True), ("depth_capped", 0), ("sent", 1530), ("affordable", 49999),
    ("cap", 99999), ("planned", 200000), ("displayed", 1819), ("displayed", False),
    ("distinct_adjustment", 1), ("headroom_ok", False), ("full_allocation", False),
])
def test_corrupted_uncapped_size_cannot_validate_a_decision(tmp_path, field, value):
    trace = uncapped_recording(tmp_path)[2]["decision_trace"]
    assert not DecisionTrace(trace, moment(4)).gaps
    trace["sizing"][field] = value
    assert DecisionTrace(trace, moment(4)).gaps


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
    assert pair["paper"] == pair["replay"] == dict(attempts=2, first_requested_shares=1530,
                                                   rejected_order_quantities=[], first_filled_shares=1530,
                                                   later_filled_shares=1819, filled_shares=3349,
                                                   filled_notional_usd=4384.30, terminal=True)


def test_matching_old_orders_do_not_validate_new_oversized_followups(tmp_path):
    rows, campaign = journal()
    campaign["recorded_submissions"] = {"legacy_depth_capped": 2}
    fit = calibrate(tmp_path, rows, campaign)
    assert fit["matched"] == 1 and not fit["allocations"]["paired"]
    assert fit["allocations"]["by_day"][DAY]["comparison"] == "legacy_sizing"


def test_rejection_then_halving_preserves_requested_and_actual_shares(tmp_path):
    rows, campaign = journal()
    campaign["recorded_submissions"] = {"uncapped": 2}
    request = dict(rows[0], quantity=199999, client_order_id="private-rejection")
    for r in rows[:4]:
        r["quantity"] = 99999
    rows[3]["filled_quantity"] = 99999
    rows[:0] = [request, dict(request, event="rejected")]
    campaign["attempts"][0].update(quantity=99999, filled_quantity=99999)
    first = dict(request, event="rejected", residual=False)
    campaign["attempts"].insert(0, first)
    pair = calibrate(tmp_path, rows, campaign)["allocations"]["by_day"][DAY]
    assert pair["comparison"] == "paired"
    assert pair["paper"]["first_requested_shares"] == 199999
    assert pair["paper"]["rejected_order_quantities"] == [199999]
    assert pair["paper"]["first_filled_shares"] == 0 and pair["paper"]["filled_shares"] == 101818
    first.update(event="canceled")
    pair = calibrate(tmp_path, rows, campaign)["allocations"]["by_day"][DAY]
    assert pair["comparison"] == "different_rejection_sequence"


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
