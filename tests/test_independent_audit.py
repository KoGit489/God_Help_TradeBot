"""Independent checks must work despite a shared replay defect or data gaps."""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
import random

import pytest

from god_help_tradebot import independent_audit as ia
from god_help_tradebot.config import STRATEGY_EPOCH, BotConfig, regular_session_strategy
from god_help_tradebot.monitor import MonitorLoop
from god_help_tradebot.paper import PaperBroker, Quote
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.state import EquityPerformanceStore

NOW = datetime(2026, 11, 27, 11, tzinfo=EASTERN)
END = NOW + timedelta(hours=3)


def trade(short=False, fallback=False, *, closed=True):
    row = dict(symbol="TEST", trade_id="hidden", direction="short" if short else "long", fallback=fallback,
               opened_at=NOW.isoformat(), entry_quantity=10, entry_notional="100", exit_quantity=0,
               exit_notional="0", daily_peak=True, strategy=STRATEGY_EPOCH)
    if closed:
        gross = 4 if fallback else 30
        amount = 100 - gross if short else 100 + gross
        row.update(exit_quantity=10, exit_notional=str(amount), exit_average_price=str(amount / 10),
                   entry_average_price="10", realized_pnl_usd=str(gross), outcome="win",
                   closed_at=(NOW + timedelta(seconds=17)).isoformat())
    return row


def ledger(active=None, trades=None, orders=None):
    fills = {f"{i}-{leg}": dict(quantity=row[f"{leg}_quantity"], notional=row[f"{leg}_notional"])
             for i, row in enumerate(trades or []) for leg in ("entry", "exit")}
    return dict(active=active or {}, trades=trades or [], orders=orders or {}, fills=fills,
                daily_reviews=dict(strategy=STRATEGY_EPOCH, started_at=(NOW - timedelta(days=1)).isoformat(),
                                   trade_offset=0))


def bracket(stop="9", target="13", side="SELL", qty=10, basis="10", combo="sensitive-id"):
    common = dict(role="PROTECTION", symbol="TEST", side=side, quantity=qty, basis=basis,
                  time_in_force="GTC", trading_session="CORE", combo_id=combo)
    return {"private": dict(common, order_type="STOP", leg="stop_loss", stop_price=stop),
            "secret": dict(common, order_type="LIMIT", leg="take_profit", limit_price=target)}


def codes(issues):
    return {i["code"] for i in issues}


@pytest.mark.parametrize("short", [True, False])
@pytest.mark.parametrize("fallback", [True, False])
def test_independent_trade_arithmetic_and_half_day(short, fallback):
    row = trade(short, fallback)
    assert ia.check_trade(row) == []
    assert "fill_quantity" in codes(ia.check_trade(dict(row, entry_quantity=True)))
    assert "fill_quantity" in codes(ia.check_trade(dict(row, exit_quantity=9)))
    for key, value, error in [
        ("exit_notional", "NaN", "fill_amount"), ("entry_average_price", 5, "average_mismatch"),
        ("outcome", "flat", "outcome_mismatch"), ("realized_pnl_usd", -10, "pnl_mismatch"),
        ("closed_at", "2026-11-27T13:00:00-05:00", "late_exit"),
        ("closed_at", "2026-11-27T11:00:00", "trade_clock"),
        ("exit_trigger", "closing_minute", "early_flatten"),
    ]:
        assert error in codes(ia.check_trade({**row, key: value}))
    assert not ia.check_trade(dict(row, closed_at=END.isoformat(), last_exit_fill_at=(
        NOW + timedelta(seconds=10)).isoformat()))
    diag = dict(realized_target=True, loss_beyond_stop=False, net_pnl_usd="3.90" if fallback else "29.90")
    assert not ia.check_trade(dict(row, diagnostic=diag))
    assert "trade_diagnostic" in codes(ia.check_trade(dict(row, diagnostic=dict(diag, realized_target=False))))


@pytest.mark.parametrize("short,fallback,stop,target", [
    (False, False, "9", "13"), (True, False, "11", "7"),
    (False, True, "9.80", "10.40"), (True, True, "10.20", "9.60")])
def test_split_protection_and_degradation(short, fallback, stop, target):
    row = trade(short, fallback, closed=False)
    first = bracket(stop, target, "BUY" if short else "SELL", 6)
    second = bracket(stop, target, "BUY" if short else "SELL", 4, combo="second")
    orders = {**first, "c": second["private"], "d": second["secret"]}
    assert not ia.check_protection(row, orders, {})
    orders["private"]["stop_price"] = "8"
    assert "protection_price" in codes(ia.check_protection(row, orders, {}))
    orders["private"]["stop_price"] = stop
    del orders["secret"]
    orders["private"].pop("combo_id")
    orders["private"].pop("leg")
    issue, = ia.check_protection(row, orders, {})
    assert (issue["code"], issue["severity"]) == ("target_coverage", "warning")
    orders["private"]["quantity"] += 1
    assert "stop_coverage" in codes(ia.check_protection(row, orders, {}))


def test_tick_direction_including_subdollar_prices():
    row = dict(trade(closed=False), entry_notional="10.01")
    orders = bracket("0.9009", "1.31", basis="1.001")
    assert not ia.check_protection(row, orders, {})
    orders["private"]["stop_price"] = "0.901"
    assert "protection_price" in codes(ia.check_protection(row, orders, {}))


def account():
    orders = bracket()
    l = ledger({"TEST": trade(closed=False)}, orders=orders)
    l["fills"] = {"entry-id": dict(quantity=10, notional="100")}
    seen = {k: dict(symbol="TEST", side="SELL", quantity=10, filled_quantity=0,
                    status="SUBMITTED", fill_price=None) for k in orders}
    seen["entry-id"] = dict(symbol="TEST", side="BUY", quantity=10, filled_quantity=10,
                            status="FILLED", fill_price="10")
    return l, dict(asof=NOW.isoformat(), positions={"TEST": 10}, orders=seen)


@pytest.mark.parametrize("fault,code", [
    ("healthy", None), ("positions", "position_mismatch"), ("cost", "fill_mismatch"),
    ("stale", "broker_unavailable"), ("pending", "broker_pending"), ("size", "order_mismatch"),
    ("stop", "stop_unverified"), ("missing", "untracked_order"), ("price", "fill_unpriced")])
def test_fresh_broker_and_ledger_crosscheck(tmp_path, fault, code):
    l, snapshot = account()
    if fault == "positions":
        snapshot["positions"]["TEST"] = -10
    if fault in ("price", "cost"):
        snapshot["orders"]["entry-id"]["fill_price"] = None if fault == "price" else "9"
    if fault == "stale":
        snapshot.update(asof=(NOW - timedelta(seconds=91)).isoformat(), positions={})
    if fault == "pending":
        snapshot.update(transition=True, positions={})
    if fault == "size":
        snapshot["orders"]["private"]["quantity"] = 11
    if fault == "stop":
        snapshot["orders"]["private"]["status"] = "REJECTED"
    if fault == "missing":
        l["orders"].pop("private")
    before = deepcopy((l, snapshot))
    result = ia.audit(l, tmp_path, NOW, broker=snapshot, session_days=0)
    assert (l, snapshot) == before
    assert not list(tmp_path.iterdir())
    assert not result["promotion_eligible"]
    output = json.dumps(result, allow_nan=False)
    assert all(private not in output for private in ("entry-id", "sensitive-id", "secret", "hidden", "private"))
    if code is None:
        assert result["issues"] == []
        assert result["metrics"]["position_check"] == "matched"
        assert result["metrics"]["fill_checks"] == result["metrics"]["stop_checks"] == 1
    else:
        assert code in codes(result["issues"])
    if fault in ("pending", "stale"):
        assert "position_mismatch" not in codes(result["issues"])


def test_active_allocation_window_and_budget(tmp_path):
    l, observed = account()
    campaign = l["allocation"] = dict(symbol="TEST", side="BUY", key="entry-id", quantity=10,
                                      budget="100", started_at=NOW.replace(hour=9, minute=31).isoformat(), fallback=False)
    assert ia.audit(l, tmp_path, NOW, broker=observed, session_days=0)["metrics"]["allocation"] == "consistent_intent"
    for key, invalid, code in (("side", "SHORT", "allocation_mismatch"), ("budget", 98, "allocation_overrun"),
                               ("started_at", NOW.isoformat(), "allocation_window")):
        changed = dict(l, allocation={**campaign, key: invalid})
        assert code in codes(ia.audit(changed, tmp_path, NOW, broker=observed, session_days=0)["issues"])


def test_ledger_review_batches_filter_epoch_and_recompute_all_four(tmp_path):
    active = ledger()
    active["trades"] = [dict(trade(), strategy="legacy", realized_pnl_usd="obsolete")]
    active["daily_reviews"]["trade_offset"] = 1
    review = dict(through_trade=5, trades=5, wins=5, target_wins=4)
    active["reviews"] = [dict(review), dict(review, through_trade=10)]
    active["fallback_reviews"] = [dict(review, net_pnl_usd="19.5")]
    board = active["top_movers"] = dict(trade_offset=1, results={}, list=[dict(review)], top3=[dict(review)])
    dates = [NOW - timedelta(days=i) for i in range(23, 0, -1)
             if ia.get_trading_session((NOW - timedelta(days=i)).date())][:10]
    for i, moment in enumerate(dates):
        row = dict(trade(fallback=i < 5), trade_id=str(i), opened_at=moment.isoformat(),
                   closed_at=(moment + timedelta(seconds=10)).isoformat())
        active["trades"].append(row)
        if i >= 5:
            board["results"][str(i)] = dict(symbol="TEST", direction="long", day=moment.date().isoformat(),
                                             status="graded", best_rank=2, top3=True, on_list=True)
    result = ia.audit(active, tmp_path, NOW, session_days=0)
    assert result["metrics"]["reviewed_trades"] == 10
    assert all(v["consistent"] for v in result["metrics"]["loggers"].values())
    assert codes(result["issues"]) == {"broker_unavailable"}
    for history in (active["reviews"], active["fallback_reviews"], board["list"], board["top3"]):
        history[0]["wins"] -= 1
    assert sum(i["code"] == "review_mismatch" for i in ia.audit(active, tmp_path, NOW, session_days=0)["issues"]) == 4


def recording(tmp_path):
    opening = NOW.isoformat()
    book = dict(symbol="TEST", bid=10, ask=10, last=10, ask_volume=40, bid_volume=20, asof=opening)
    trace = dict(version=1, stages=[dict(stage=stage, symbol="TEST", time=opening, book=book)
                                    for stage in ("validate", "submit")],
                 entry=dict(symbol="TEST", quantity=10, side="BUY", fallback=True),
                 sizing=dict(planned=10, cap=199_999, affordable=10, sent=10, distinct_adjustment=0,
                             full_allocation=True, headroom_ok=True))
    exit_at = (NOW + timedelta(seconds=12)).isoformat()
    rows = [dict(time=opening, review_seed=dict(ledger=ledger())),
            dict(time=opening, snapshots=[dict(symbol="TEST", price=10)]),
            dict(time=opening, selection_checks={}, decision_trace=trace, quotes=[dict(book)]),
            dict(time=exit_at, quotes=[dict(book, asof=exit_at)])]
    return tmp_path / f"{NOW.date()}.jsonl", rows


@pytest.mark.parametrize("fault,expected", [
    ("none", []), ("seed", ["missing_review_seed"]), ("future", ["submission_book_conflict", "missing_entry_depth"]),
    ("mismatch", ["trade_unverified"]), ("bad_headroom", ["sizing_mismatch"]), ("timing", ["malformed_record"]),
    ("sizing", ["sizing_mismatch"]), ("short", ["unverified_borrow"]), ("clock", ["submission_window"]),
    ("roster", ["missing_candidate_roster"]), ("shadow", ["shadow_interruption"]),
    ("trace", ["missing_trace"]), ("depth", ["unverified_submission"]),
])
def test_raw_capture_evidence_distinguishes_complete_gapped_and_unusable(tmp_path, fault, expected):
    path, rows = recording(tmp_path)
    row = trade(fallback=True)
    trace = rows[2]["decision_trace"]
    if fault == "seed":
        rows[0]["review_seed"]["ledger"]["daily_reviews"]["strategy"] = "legacy"
    elif fault == "future":
        rows[2]["quotes"][0]["asof"] = END.isoformat()
    elif fault == "mismatch":
        row["symbol"] = "OTHER"
    elif fault == "bad_headroom":
        trace["sizing"]["headroom_ok"] = False
    elif fault == "timing":
        trace["stages"][0]["time"] = END.isoformat()
    elif fault == "sizing":
        trace["sizing"]["affordable"] = 11
        trace["sizing"]["planned"] = 11
    elif fault == "short":
        trace["entry"]["side"] = "SHORT"
        row = trade(short=True, fallback=True)
    elif fault == "clock":
        trace["entry"]["fallback"] = False
    elif fault == "roster":
        rows[1]["snapshots"] = []
    elif fault == "trace":
        rows[2].pop("decision_trace")
    elif fault == "shadow":
        health = tmp_path / "shadow" / "health"
        health.mkdir(parents=True)
        (health/path.name).touch()
    elif fault == "depth":
        trace["stages"][-1]["book"]["ask_volume"] = 0
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    report = ia.audit(ledger(trades=[row]), tmp_path, END, session_days=1)
    day, = report["sessions"]
    if fault == "none":
        assert day["gaps"] == [] and day["trade_match"] == "matched"
        assert codes(report["issues"]) == {"broker_unavailable"}
    else:
        assert set(expected) <= set(day["gaps"])
        assert "session_evidence" in codes(report["issues"])


def test_never_promote_a_missing_session_or_alert_for_old_strategy(tmp_path):
    l = ledger()
    result = ia.audit(l, tmp_path, END)
    current, *prior = result["sessions"]
    assert current["day"] == str(NOW.date())
    assert not current["complete_scan"] and current["gaps"] == ["missing_recording", "no_settled_trade"]
    assert result["metrics"]["sessions_with_gaps"] == 1
    assert len(prior) == 2 and all(not d["current_epoch"] for d in prior)
    assert sum(i["severity"] == "warning" for i in result["issues"]) == 1


def test_session_scans_skip_open_market_and_bound_input(tmp_path):
    path, rows = recording(tmp_path)
    path.write_bytes(b"X" * (4 * 1024 * 1024 + 10))
    assert ia.audit(ledger(), tmp_path, NOW, session_days=1)["sessions"][0]["day"] != str(NOW.date())
    assert ia.audit(ledger(), tmp_path, END, session_days=1)["sessions"][0]["gaps"][0] == "scan_limit"
    with pytest.raises(ValueError):
        ia.audit(ledger(), tmp_path, END, session_days=11)
    with pytest.raises(ValueError):
        ia.audit(ledger(), tmp_path, END.replace(tzinfo=None))


@pytest.mark.parametrize("short", [True, False])
def test_actual_monitor_recorder_preserves_sizing_and_uses_distinct_shares(tmp_path, short):
    when = [NOW]
    recorder = SessionRecorder(tmp_path / "data")
    account = PaperBroker(5_000_000)
    account.get_buying_power = lambda: account.cash
    store = EquityPerformanceStore(tmp_path/"ledger.json", "paper")
    store.start_daily_reviews(NOW)
    snapshot = MarketSnapshot("AAA", 10, -5 if short else 5, 300000, 100000, 10, 10, 9, 11)
    monitor = MonitorLoop(account, regular_session_strategy(BotConfig()), recorder=recorder,
                          snapshot_provider=lambda: [snapshot], performance_store=store,
                          allow_entries=True, allow_shorts=True, now_provider=lambda: when[0])
    qty = 199_999
    for i in range(2):
        account.process_quote(Quote("AAA", Decimal(10), Decimal(10), Decimal(10),
                                    Decimal(31), Decimal(23), asof=when[0]))
        order, = monitor.run_once().entries
        assert order.quantity == qty - i
        when[0] += timedelta(seconds=5)
    rows = [json.loads(r) for r in recorder._path_for(NOW).read_text().splitlines()]
    evidence = [r["decision_trace"]["sizing"] for r in rows if r.get("decision_trace", {}).get("entry")]
    assert [s["distinct_adjustment"] for s in evidence] == [0, 1]
    assert all(s["depth_capped"] is False and s["displayed"] == (31 if short else 23) for s in evidence)
    assert all(s["headroom_ok"] and s["full_allocation"] and "budget" not in s for s in evidence)
    result = ia.audit(store.data, recorder.data_dir, END, session_days=1)
    day, = result["sessions"]
    assert day["submissions"] == 2 and day["submitted_shares"] == 2 * qty - 1
    assert day["above_displayed_submissions"] == 2 and day["depth_limited_submissions"] == 0
    assert day["entry_depth"] and day["review_seed"]
    assert not set(day["gaps"]) - {"no_settled_trade"}


def test_invalid_account_evidence_is_reported_without_echoing_payload(tmp_path):
    rng = random.Random(916)
    for _ in range(200):
        state, seen = account()
        name = rng.choice(("orders", "fills", "active", "trades", "daily_reviews"))
        state[name] = rng.choice(("sensitive", None, False, 1, [{"private": "invalid"}]))
        report = ia.audit(state, tmp_path, NOW, broker=seen)
        assert report["issues"]
        assert "sensitive" not in json.dumps(report, allow_nan=False)


def test_accounting_binds_current_turnover_to_fill_checkpoints(tmp_path):
    state = ledger(trades=[trade(fallback=True)])
    assert ia.audit(state, tmp_path, END, session_days=0)["metrics"]["checkpoint_totals"] == "matched"
    state["fills"]["0-entry"]["notional"] = 101
    assert "checkpoint_mismatch" in codes(ia.audit(state, tmp_path, END, session_days=0)["issues"])
    state["trades"][0]["strategy"] = "legacy"
    result = ia.audit(state, tmp_path, END, session_days=0)
    assert "checkpoint_mismatch" not in codes(result["issues"])
    assert result["metrics"]["checkpoint_totals"] == "mixed_epochs"


@pytest.mark.parametrize("fault,expected", [("repeated", "repeated_submission"), ("clock", "record_clock"),
                                             ("orphan", "trade_unverified")])
def test_hold_and_allocation_records_cannot_replace_initial_submission(tmp_path, fault, expected):
    path, rows = recording(tmp_path)
    if fault == "repeated":
        rows.insert(3, rows[2])
    elif fault == "clock":
        rows[-1]["time"] = (NOW - timedelta(seconds=1)).isoformat()
    else:
        rows[2]["allocation_check"] = True
        rows[2]["decision_trace"]["stages"][0]["stage"] = "allocation"
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    report = ia.audit(ledger(trades=[trade(fallback=True)]), tmp_path, END, session_days=1)
    assert expected in report["sessions"][0]["gaps"]


def split_entry(short=False, *, fallback=True):
    """A 1,530-share first slice, followed by 1,819 shares and an early exit."""
    start = NOW if fallback else NOW.replace(hour=9, minute=31)

    def stamp(seconds):
        return (start + timedelta(seconds=seconds)).isoformat()

    def decision(shares, price, age, followup):
        quote = dict(symbol="TEST", bid=price, ask=price, last=price, asof=stamp(age),
                     bid_volume=shares if short else 225, ask_volume=225 if short else shares)
        sizing = dict(sent=shares, displayed=shares, planned=199999, affordable=199999, cap=199999,
                      full_allocation=True, distinct_adjustment=0, headroom_ok=True)
        trace = dict(version=1, stages=[dict(stage=s, time=stamp(age), symbol="TEST", book=quote)
                                       for s in ("allocation" if followup else "validate", "submit")],
                     sizing=sizing, entry=dict(symbol="TEST", side="SHORT" if short else "BUY",
                                               fallback=fallback, quantity=shares))
        return dict(time=stamp(age), allocation_check=followup, quotes=[quote],
                    selection_checks={}, decision_trace=trace)

    rows = [dict(time=stamp(0), review_seed=dict(ledger=ledger())),
            dict(time=stamp(0), snapshots=[dict(symbol="TEST", price=1.32)]),
            decision(1530, 1.32, 0, False), decision(1819, 1.30, 12, True)]
    if short:
        for index in (2, 3):
            rows[index]["short_request"] = dict(token=str(index))
        rows.append(dict(time=stamp(15), short_fill=dict(symbol="TEST", token="3", quantity=1819)))
    row = dict(trade(short=short, fallback=fallback), opened_at=stamp(5), closed_at=stamp(21),
               entry_quantity=3349, entry_notional="4384.30",
               entry_average_price=str(Decimal("4384.30") / 3349),
               exit_quantity=3349, exit_notional="4320.21", exit_average_price="1.29",
               realized_pnl_usd="64.09" if short else "-64.09", outcome="win" if short else "loss",
               allocation_budget_usd="900000", allocation_stop_reason="private-stop-detail",
               entry_chunks=2)
    return ledger(trades=[row]), rows


def scan_split(tmp_path, state, rows):
    (tmp_path / f"{NOW.date()}.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return ia.audit(state, tmp_path, END, session_days=1)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_large_submission_does_not_imply_a_large_fill(tmp_path, short, fallback):
    state, rows = split_entry(short, fallback=fallback)
    state["trades"][0]["entry_chunks"] = 1
    trace = rows[2]["decision_trace"]
    trace["sizing"].update(depth_capped=False, sent=199_999)
    trace["entry"].update(quantity=199_999)
    rows[2]["quotes"][0]["bid_volume" if short else "ask_volume"] += 0.75
    rows[3] = dict(time=rows[3]["time"], quotes=rows[3]["quotes"])
    if short:
        rows[4]["short_fill"].update(token="2", quantity=3349)
    result = scan_split(tmp_path, state, rows)
    day, = result["sessions"]
    assert day["trade_match"] == "matched" and not day["gaps"]
    assert day["first_submitted_shares"] == 199_999 and day["followup_submitted_shares"] == 0
    assert day["above_displayed_submissions"] == 1 and day["depth_limited_submissions"] == 0
    assert day["allocation"]["filled_shares"] == 3349 and day["allocation"]["utilization_pct"] == 0.4871


@pytest.mark.parametrize("continuation", [True, False])
def test_uncapped_continuation_requires_priced_predecessor_but_fresh_attempt_does_not(tmp_path, continuation):
    state, rows = split_entry()
    for row in rows[2:4]:
        trace = row["decision_trace"]
        trace["sizing"].update(depth_capped=False, sent=199_999)
        trace["entry"]["quantity"] = 199_999
    if not continuation:
        rows[3]["allocation_check"] = False
        rows[3]["decision_trace"]["stages"][0]["stage"] = "validate"
        state["trades"][0].update(entry_chunks=1, opened_at=(NOW + timedelta(seconds=13)).isoformat())
        at = (NOW + timedelta(seconds=14)).isoformat()
        rows.append(dict(time=at, quotes=[dict(rows[3]["quotes"][0], asof=at)]))
    day, = scan_split(tmp_path, state, rows)["sessions"]
    assert day["gaps"] == (["trade_unverified"] if continuation else [])
    assert day["allocation"]["filled_shares"] == 3349


@pytest.mark.parametrize("extra", [0, 100, 199_998])
def test_uncapped_followup_may_be_unfilled_partial_or_complete(tmp_path, extra):
    state, rows = split_entry()
    for i, item in enumerate(rows[2:4]):
        trace = item["decision_trace"]
        trace["sizing"].update(depth_capped=False, sent=199_999 - i, distinct_adjustment=i)
        trace["entry"]["quantity"] = 199_999 - i
    shares = 199_999 + extra
    cost = 199_999 * Decimal("1.32") + extra * Decimal("1.30")
    proceeds = shares * Decimal("1.29")
    settled = dict(state["trades"][0], entry_quantity=shares, exit_quantity=shares,
                   entry_notional=str(cost), exit_notional=str(proceeds), realized_pnl_usd=str(proceeds - cost),
                   entry_average_price=str(cost / shares), entry_chunks=2 if extra else 1)
    report = scan_split(tmp_path, ledger(trades=[settled]), rows)
    session, = report["sessions"]
    assert not session["gaps"] and session["allocation"]["filled_shares"] == shares
    assert session["submitted_shares"] == 399_997 and session["above_displayed_submissions"] == 2
    assert codes(report["issues"]) == {"broker_unavailable"}


@pytest.mark.parametrize("fault,gap", [
    ("legacy", "submission_depth"), ("policy", "malformed_record"),
    ("missing_depth", "displayed_depth_mismatch"), ("wrong_depth", "displayed_depth_mismatch"),
    ("old_slice", "sizing_mismatch"), ("excess_cap", "sizing_mismatch"),
    ("excess_sent", "sizing_mismatch"), ("invented_adjustment", "sizing_mismatch"),
    ("cash", "sizing_mismatch"), ("headroom", "sizing_mismatch"),
    ("allocation", "sizing_mismatch"), ("incorrect_halving", "share_limit_retry"),
    ("unrelated_refusal", None), ("halved", None), ("cash_limited", None),
])
def test_uncapped_orders_still_require_verifiable_sizing(tmp_path, fault, gap):
    path, rows = recording(tmp_path)
    item = rows[2]
    trace = item["decision_trace"]
    sizing = trace["sizing"]
    sizing.update(depth_capped=False, planned=199_999, affordable=199_999, displayed=40)
    shares = 199_999
    if fault == "legacy":
        del sizing["depth_capped"]
    elif fault == "policy":
        sizing["depth_capped"] = 0
    elif fault == "missing_depth":
        del sizing["displayed"]
    elif fault == "wrong_depth":
        sizing["displayed"] = 20
    elif fault == "old_slice":
        shares = 40
    elif fault == "excess_cap":
        sizing["cap"] += 1
    elif fault == "excess_sent":
        shares += 1
    elif fault == "invented_adjustment":
        sizing["distinct_adjustment"] = 199_959
        shares = 40
    elif fault == "cash":
        sizing["affordable"] -= 1
    elif fault == "headroom":
        sizing["headroom_ok"] = False
    elif fault == "allocation":
        sizing["full_allocation"] = False
    elif fault in ("halved", "incorrect_halving"):
        item["rejected_sizes"] = {"TEST:BUY": 199_999}
        shares = sizing["cap"] = 99_999 if fault == "halved" else 100_000
    elif fault == "unrelated_refusal":
        item["rejected_sizes"] = {"OTHER:BUY": 99_999, "TEST:SHORT": 99_999}
    elif fault == "cash_limited":
        shares = sizing["affordable"] = 1800
    sizing["sent"] = trace["entry"]["quantity"] = shares
    state = ledger(trades=[trade(fallback=True)])
    session, = scan_split(tmp_path, state, rows)["sessions"]
    if gap is None:
        assert not session["gaps"] and session["above_displayed_submissions"] == 1
    else:
        assert gap in session["gaps"]


@pytest.mark.parametrize("field", ["chunk_limit", "quantity"])
def test_independent_active_oversize_is_rejected(tmp_path, field):
    state, broker = account()
    state["allocation"] = dict(symbol="TEST", side="BUY", key="entry-id", quantity=10,
                               budget="250", started_at=NOW.replace(hour=9, minute=31).isoformat(), fallback=False)
    state["allocation"][field] = 200_000
    if field == "quantity":
        state["orders"]["entry-id"] = dict(symbol="TEST", role="ENTRY", side="BUY", quantity=200_000,
                                             order_type="MARKET")
    issues = codes(ia.audit(state, tmp_path, NOW, broker=broker, session_days=0)["issues"])
    assert "allocation_mismatch" in issues
    if field == "quantity":
        assert "entry_terms" in issues


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("legacy", [False, True])
def test_filled_shares_and_usage_distinguish_first_slice_from_final_allocation(tmp_path, short, legacy):
    state, rows = split_entry(short)
    if legacy:
        for key in ("allocation_budget_usd", "entry_chunks", "allocation_stop_reason"):
            del state["trades"][0][key]
        for row in rows[2:4]:
            del row["decision_trace"]["sizing"]["displayed"]
    report = scan_split(tmp_path, state, rows)
    session, = report["sessions"]
    assert not session["gaps"]
    assert codes(report["issues"]) == {"broker_unavailable"}
    assert session["trade_match"] == "matched"
    assert session["first_submitted_shares"] == 1530 and session["submitted_shares"] == 3349
    assert session["followup_submissions"] == 1 and session["followup_submitted_shares"] == 1819
    assert session["depth_limited_submissions"] == 2
    allocation = session["allocation"]
    assert report["metrics"]["last_allocation"] == allocation
    assert allocation["filled_shares"] == 3349
    assert allocation["filled_chunks"] == (None if legacy else 2)
    assert allocation["utilization_pct"] == (None if legacy else 0.4871)
    assert allocation["budget_status"] == ("unknown" if legacy else "within_budget")
    assert all(value not in json.dumps(report) for value in ("900000", "private-stop-detail", "4384.30", "hidden"))


@pytest.mark.parametrize("case,gap", [("wrong_displayed", "displayed_depth_mismatch"),
                                      ("borrowed_depth", "allocation_depth_reused"),
                                      ("followup_before_fill", "allocation_clock"),
                                      ("followup_after_close", "allocation_clock"),
                                      ("changed_tier", "allocation_identity"),
                                      ("too_few_filled_orders", "trade_unverified"),
                                      ("too_many_filled_orders", "trade_unverified")])
def test_multi_order_sizing_evidence_rejects_unverified_claims(tmp_path, case, gap):
    state, rows = split_entry()
    trade_row = state["trades"][0]
    if case == "wrong_displayed":
        rows[3]["decision_trace"]["sizing"]["displayed"] = 1820
    elif case == "borrowed_depth":
        rows[3]["quotes"][0]["asof"] = rows[2]["quotes"][0]["asof"]
    elif case == "followup_before_fill":
        trade_row["opened_at"] = (NOW + timedelta(seconds=13)).isoformat()
    elif case == "followup_after_close":
        trade_row["closed_at"] = (NOW + timedelta(seconds=10)).isoformat()
    elif case == "changed_tier":
        rows[3]["decision_trace"]["entry"]["fallback"] = False
    else:
        trade_row["entry_chunks"] = 1 if case == "too_few_filled_orders" else 3
    result = scan_split(tmp_path, state, rows)
    assert gap in result["sessions"][0]["gaps"]
    assert "session_evidence" in codes(result["issues"])


def test_partial_cancellation_reports_only_priced_shares_and_flags_a_real_overrun(tmp_path):
    state, rows = split_entry()
    trade_row = state["trades"][0]
    trade_row.update(entry_quantity=2000, exit_quantity=2000, entry_notional="2630.60", exit_notional="2580",
                     entry_average_price="1.3153", realized_pnl_usd="-50.60")
    state = ledger(trades=[trade_row])
    result = scan_split(tmp_path, state, rows)
    day, = result["sessions"]
    assert day["trade_match"] == "matched" and not day["gaps"]
    assert day["allocation"]["filled_shares"] == 2000 and day["submitted_shares"] == 3349
    assert day["allocation"]["utilization_pct"] == 0.2923
    trade_row.update(allocation_budget_usd="2600")
    report = scan_split(tmp_path, state, rows)
    assert "allocation_overrun" in codes(report["issues"])
    assert report["metrics"]["last_allocation"]["utilization_pct"] > 100


@pytest.mark.parametrize("invalid", [True, 0, -1, "NaN", "Infinity", "bad", None])
def test_corrupt_budget_never_silently_reports_zero_or_full_usage(tmp_path, invalid):
    state, rows = split_entry()
    state["trades"][0]["allocation_budget_usd"] = invalid
    report = scan_split(tmp_path, state, rows)
    assert "allocation_evidence" in codes(report["issues"])
    assert report["metrics"]["last_allocation"]["utilization_pct"] is None
    assert report["metrics"]["last_allocation"]["budget_status"] == "invalid"


def test_active_utilization_uses_priced_entry_notional_and_frozen_basis(tmp_path):
    state, broker = account()
    trade_row = state["active"]["TEST"]
    trade_row.update(entry_chunks=1, allocation_budget_usd="250")
    state["allocation"] = dict(symbol="TEST", side="BUY", key="entry-id", quantity=10,
                               budget="250", started_at=NOW.replace(hour=9, minute=31).isoformat(), fallback=False)
    report = ia.audit(state, tmp_path, NOW, broker=broker, session_days=0)
    assert report["issues"] == []
    assert report["metrics"]["active_allocation"]["utilization_pct"] == 40
    state["allocation"]["budget"] = "350"
    bad = ia.audit(state, tmp_path, NOW, broker=broker, session_days=0)
    assert "allocation_mismatch" in codes(bad["issues"])
    assert bad["metrics"]["active_allocation"]["utilization_pct"] is None
    state["allocation"] = None
    stopped = ia.audit(state, tmp_path, NOW, broker=broker, session_days=0)
    assert stopped["metrics"]["active_allocation"]["utilization_pct"] == 40
