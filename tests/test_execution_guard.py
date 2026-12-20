"""Power-loss and contradictory account replays against a credential-free fake SDK."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import json
import os
import subprocess
import sys

import pytest

from god_help_tradebot import state
from god_help_tradebot.broker import WebullSandboxBroker, WebullSessionConfig
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.execution_guard import exclusive_runner
from god_help_tradebot.monitor import MonitorLoop, LoopSummary
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperOrder, Quote
from god_help_tradebot.runner import _closing_reserve
from god_help_tradebot.schedule import EASTERN, get_trading_session
from god_help_tradebot.state import EquityPerformanceStore, StateStore
from test_exits import held
from test_paper import _sdk_session, _FakeResponse


class PowerLoss(BaseException):
    pass


def fixture(root, session=None, now=None):
    session = session or _sdk_session(accounts=[{"account_id": "cfg-1"}])
    now = now or [datetime(2026, 12, 15, 9, 31, 0, tzinfo=EASTERN)]
    broker = WebullSandboxBroker(session=session, config=WebullSessionConfig())
    broker.get_buying_power = lambda: Decimal("1000")
    broker.get_execution_quote = broker.get_latest_quote = lambda symbol: Quote(
        symbol, *([Decimal("10")] * 3), Decimal("500"), Decimal("500"), asof=now[0])
    api = session.trade_client.order_v3
    if not hasattr(api, "get_order_open"):
        api.get_order_open = lambda *args, **kw: _FakeResponse([])
    ledger = EquityPerformanceStore(root / "equity_performance.json", "cfg-1")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), performance_store=ledger,
                       state_store=StateStore(root / "plans.json"), now_provider=lambda: now[0])
    return loop, session, api, now


def events(root):
    return [json.loads(row) for row in (root / "equity_performance.orders.log").read_text().splitlines()]


def submit(loop, short=False, fallback=False):
    return loop._submit_execution_order(
        "TEST", OrderSide.SHORT if short else OrderSide.BUY, 10, OrderType.MARKET, LoopSummary(),
        trading_session="CORE", entry=True, fallback=fallback, entry_profile="example", campaign_value=1000)


def accepted_without_receipt(root, loop, api, session, *, short=False, fallback=False, crash=False):
    original = api.place_order
    account = session.trade_client.account_v2

    def lost(account_id, orders, **kwargs):
        item, = orders
        key = item["client_order_id"]
        snapshot = json.loads(loop.performance_store.path.read_text())
        assert snapshot["orders"][key]["role"] == "ENTRY"
        assert snapshot["submission_uncertain"]["ids"] == [key]
        intent, = events(root)
        assert intent["client_order_id"] == key and intent["fallback"] is fallback
        original(account_id, orders, **kwargs)
        api.details[key] = dict(item, total_quantity=item["quantity"], status="FILLED", filled_quantity=10,
                               filled_avg_price="10")
        account._positions = [{"symbol": "TEST", "quantity": -10 if short else 10, "average_price": "10"}]
        raise PowerLoss() if crash else TimeoutError("acknowledgement lost")

    api.place_order = lost
    with pytest.raises(PowerLoss if crash else TimeoutError):
        submit(loop, short, fallback)
    api.place_order = original
    assert loop.protection_urgent
    return next(iter(api.details))


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("crash", [False, True])
def test_lost_entry_receipt_recovers_exact_fill_and_protects_both_tiers(tmp_path, short, fallback, crash):
    loop, session, api, now = fixture(tmp_path)
    if fallback:
        now[0] = now[0].replace(hour=10)
    key = accepted_without_receipt(tmp_path, loop, api, session, short=short, fallback=fallback, crash=crash)
    if crash:
        loop, *_ = fixture(tmp_path, session, now)
    summary = loop.run_once()
    assert not any(e.kind == "error" for e in summary.events), summary.events
    assert any(e.kind == "submission_reconciled" for e in summary.events)
    assert len(api.placed) == 2
    target, stop = api.placed[-1][1]
    assert Decimal(target["limit_price"]) == 10 + (-1 if short else 1) * Decimal(".4" if fallback else "3")
    assert Decimal(stop["stop_price"]) == 10 + (1 if short else -1) * Decimal(".2" if fallback else "1")
    ledger = loop.performance_store.data
    assert not ledger.get("submission_uncertain")
    assert ledger["fills"][key]["quantity"] == 10
    assert ledger["active"]["TEST"]["entry_profile"] == "example"
    observed = [e["event"] for e in events(tmp_path) if e["client_order_id"] == key]
    assert observed == ["intent"] + ([] if crash else ["uncertain"]) + ["recovered", "filled"]


@pytest.mark.parametrize("conflict", [
    "no_detail", "wrong_id", "wrong_symbol", "wrong_side", "wrong_qty", "no_price", "no_quantity",
    "stale_position", "wrong_position", "pending", "wrong_type", "foreign", "disappearing", "manual_pause",
])
def test_ambiguous_account_never_duplicates_or_assumes_a_fill(tmp_path, conflict):
    loop, session, api, now = fixture(tmp_path)
    key = accepted_without_receipt(tmp_path, loop, api, session)
    row = api.details[key]
    if conflict == "no_detail":
        api.details.clear()
    elif conflict == "wrong_id":
        row["client_order_id"] = "wrong"
    elif conflict == "wrong_symbol":
        row["symbol"] = "OTHER"
    elif conflict == "wrong_side":
        row["side"] = "SHORT"
    elif conflict == "wrong_qty":
        row["total_quantity"] = 11
    elif conflict == "no_price":
        del row["filled_avg_price"]
    elif conflict == "no_quantity":
        del row["filled_quantity"]
    elif conflict == "stale_position":
        session.trade_client.account_v2._positions = []
    elif conflict == "wrong_position":
        session.trade_client.account_v2._positions[0]["quantity"] = -10
    elif conflict == "pending":
        row["status"] = "PENDING_CANCEL"
    elif conflict == "wrong_type":
        row["order_type"] = "LIMIT"
    elif conflict == "foreign":
        api.get_order_open = lambda *a, **kw: _FakeResponse(
            [] if "last_client_order_id" in kw else [{"client_order_id": "other"}])
    elif conflict == "disappearing":
        reads = iter([session.trade_client.account_v2._positions, []] * 3)
        session.trade_client.account_v2.get_account_position = lambda _: _FakeResponse(next(reads))
    else:
        loop.performance_store.data["paused"] = True
        loop.performance_store.data["submission_uncertain"].pop("ids")
    for _ in range(3):
        now[0] += timedelta(seconds=5)
        summary = loop.run_once()
        assert any(e.kind == "order_submission_uncertain" for e in summary.events)
        assert len(api.placed) == 1 and not api.canceled
        assert not loop.performance_store.data["fills"]
        assert loop.performance_store.data["submission_uncertain"]["client_order_id"] == key


@pytest.mark.parametrize("cut", ["before_replace", "before_archive", "before_send", "after_receipt"])
def test_prepublication_and_dispatch_crashes_fail_closed(tmp_path, monkeypatch, cut):
    loop, session, api, now = fixture(tmp_path)
    ledger = loop.performance_store

    def power_loss(*args, **kwargs):
        raise PowerLoss()

    with monkeypatch.context() as faults:
        if cut == "before_replace":
            faults.setattr(state, "replace_state_file", power_loss)
        elif cut == "before_archive":
            faults.setattr(state, "append_event", power_loss)
        elif cut == "before_send":
            faults.setattr(api, "place_order", power_loss)
        else:
            faults.setattr(ledger, "submission_result", power_loss)
        with pytest.raises(PowerLoss):
            submit(loop)
    restarted, *_ = fixture(tmp_path, session, now)
    assert len(api.placed) == int(cut == "after_receipt")
    if cut == "before_replace":
        assert not restarted.performance_store.recovery_ids
        return
    for _ in range(3):
        restarted.run_once()
    assert restarted.performance_store.data["submission_uncertain"]
    assert len(api.placed) == int(cut == "after_receipt")


def test_missing_primary_ledger_after_activity_never_starts_blank(tmp_path):
    loop, *_ = fixture(tmp_path)
    submit(loop)
    path = loop.performance_store.path
    path.rename(path.with_suffix(".unavailable"))
    with pytest.raises(RuntimeError, match="prior activity"):
        fixture(tmp_path)


@pytest.mark.parametrize("delay", [31, 200])
def test_disk_delay_cannot_stale_an_entry(tmp_path, delay):
    loop, _, api, now = fixture(tmp_path)
    begin = loop.performance_store.begin_submission

    def slow_disk(*args, **kw):
        begin(*args, **kw)
        now[0] += timedelta(seconds=delay)

    loop.performance_store.begin_submission = slow_disk
    with pytest.raises(ValueError, match="expired"):
        submit(loop)
    assert not loop.performance_store.data.get("submission_uncertain") and not api.placed
    assert [row["event"] for row in events(tmp_path)] == ["intent", "expired"]


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_two_empty_positions_cannot_strip_protection_or_authorize_entry(tmp_path, short, fallback):
    loop, broker, ledger, now, quote = held(tmp_path, short=short, fallback=fallback)
    original = broker.get_positions
    legs = loop._protection_orders()
    broker.get_positions = lambda: {}
    for i in range(3):
        summary = loop.run_once()
        assert not summary.entries and not summary.exits
        assert any(e.kind == "position_disputed" for e in summary.events)
        assert loop.protection_urgent and loop._protection_orders() == legs
    broker.get_positions = original
    loop.run_once()
    assert not loop.protection_urgent
    assert loop._protection_orders() == legs


@pytest.mark.parametrize("date", [(2026, 11, 27), (2026, 12, 10)])
def test_account_delay_is_escalated_before_close_and_half_day(tmp_path, date):
    loop, broker, ledger, now, quote = held(tmp_path, moment=datetime(*date, 10, 0, tzinfo=EASTERN))
    session = get_trading_session(now[0].date())
    now[0] = session.exit_time - timedelta(seconds=15)
    assert _closing_reserve(now[0]) and not _closing_reserve(session.market_close)
    assert not _closing_reserve(session.exit_time - timedelta(seconds=181))
    loop.error_backoff_seconds = 30
    summary = LoopSummary()
    loop._start_read_pause(summary)
    assert any(e.kind == "closing_deadline_risk" for e in summary.events)
    assert loop._account_retry_at == now[0].timestamp() + 30


@pytest.mark.parametrize("failure", [None, "cursor_loop", "bad_id", "conflicting_price", "api_error"])
def test_history_multiple_pages_are_verified_before_a_price_is_used(tmp_path, failure):
    loop, _, api, _ = fixture(tmp_path)
    order = PaperOrder(1, "TEST", OrderSide.BUY, 10, OrderType.MARKET, client_order_id="wanted", filled_quantity=10)
    seen = []

    def next_page(account, **kw):
        cursor = kw.get("last_client_order_id")
        seen.append(cursor)
        good = dict(client_order_id="wanted", filled_quantity=10, filled_avg_price="2", status="FILLED")
        if not cursor or failure == "cursor_loop":
            items = [dict(client_order_id=str(i)) for i in range(100)]
            if failure == "conflicting_price":
                items[0] = dict(good, filled_avg_price="3")
            if failure == "bad_id":
                items[-1] = {}
            return _FakeResponse(items)
        return _FakeResponse(dict(orders=[good], success=failure != "api_error"))

    api.get_order_history = next_page
    loop.broker._recover_filled_prices_from_history([order])
    assert order.fill_price == (Decimal("2") if failure is None else None)
    assert seen == ([None] if failure == "bad_id" else [None, "99"])


def test_active_remote_inventory_conflict_pauses_until_clean_without_canceling(tmp_path):
    loop, _, api, now = fixture(tmp_path)
    api.get_order_open = lambda *args, **kw: _FakeResponse(
        [] if "last_client_order_id" in kw else [{"client_order_id": "foreign"}])
    summary = LoopSummary()
    assert not loop._verify_active_orders(summary)
    assert loop.protection_urgent and summary.events[-1].kind == "broker_discrepancy"
    api.get_order_open = lambda *args, **kw: _FakeResponse([])
    assert not loop._verify_active_orders(summary)
    now[0] += timedelta(seconds=5)
    assert loop._verify_active_orders(summary)
    assert not loop.protection_urgent and not api.canceled


def test_runner_owner_excludes_concurrent_process_and_releases_on_exit(tmp_path):
    command = [sys.executable, "-B", "-c", "from god_help_tradebot.execution_guard import exclusive_runner\n"
               "with exclusive_runner(): print('owned')"]
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(state.__file__)))
    with exclusive_runner():
        child = subprocess.run(command, capture_output=True, cwd=tmp_path, env=env, timeout=20)
        assert child.returncode != 0 and b"Startup blocked" in child.stderr
    child = subprocess.run(command, capture_output=True, cwd=tmp_path, env=env, timeout=20)
    assert child.returncode == 0 and child.stdout.strip() == b"owned"


@pytest.mark.parametrize("mode", ["single", "duplicated", "unpriced", "unconfirmed"])
def test_absent_details_need_a_unique_terminal_history_record(tmp_path, mode):
    loop, session, api, now = fixture(tmp_path)
    key = accepted_without_receipt(tmp_path, loop, api, session)
    row = api.details.pop(key)
    if mode == "unpriced":
        del row["filled_avg_price"]
    if mode == "unconfirmed":
        row["status"] = "UNKNOWN"
    api.get_order_history = lambda *a, **kw: _FakeResponse([row] * (2 if mode == "duplicated" else 1))
    recovered = loop._recover_submission(LoopSummary())
    assert recovered is (mode == "single")
    assert loop.protection_urgent is (not recovered)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("fault", [None, "missing", "price", "combo", "side"])
def test_both_bracket_legs_must_agree_after_lost_ack(tmp_path, short, restart, fault):
    loop, session, api, now = fixture(tmp_path)
    key = accepted_without_receipt(tmp_path, loop, api, session, short=short)
    original = api.place_order

    def ack_lost(account, orders, client_combo_order_id=None):
        original(account, orders, client_combo_order_id)
        snapshot = json.loads(loop.performance_store.path.read_text())
        assert set(snapshot["submission_uncertain"]["ids"]) == set(snapshot["orders"])
        assert len(snapshot["orders"]) == 2 and key not in snapshot["orders"]
        for item in orders:
            api.details[item["client_order_id"]] = dict(
                item, status="SUBMITTED", filled_quantity="0", total_quantity=item["quantity"],
                client_combo_order_id=client_combo_order_id)
        raise TimeoutError("unanswered bracket")

    api.place_order = ack_lost
    loop.run_once()
    assert loop.performance_store.data["submission_uncertain"]["role"] == "PROTECTION"
    assert len(api.placed) == 2 and loop.protection_urgent
    api.place_order = original
    target, stop = [row for k, row in api.details.items() if k != key]
    if fault == "missing":
        del api.details[target["client_order_id"]]
    if fault == "price":
        stop["stop_price"] = "0.01"
    if fault == "combo":
        target["client_combo_order_id"] = "stranger"
    if fault == "side":
        stop["side"] = "SHORT"
    api.get_order_open = lambda *a, **kw: _FakeResponse(
        [] if "last_client_order_id" in kw else [target, stop])
    now[0] += timedelta(seconds=7)
    if restart:
        loop, *_ = fixture(tmp_path, session, now)
    result = loop.run_once()
    assert not any(e.kind == "error" for e in result.events), result.events
    assert bool(loop.performance_store.data.get("submission_uncertain")) is bool(fault)
    assert bool(loop.protection_urgent) is bool(fault)
    if not fault:
        assert len(loop._protection_orders()) == 2
    assert len(api.placed) == 2 and not api.canceled


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_missing_response_to_market_exit_is_resolved_exactly_once(tmp_path, short, restart):
    loop, session, api, now = fixture(tmp_path)
    accepted_without_receipt(tmp_path, loop, api, session, short=short)
    assert loop._recover_submission(LoopSummary())
    loop._log_fills(LoopSummary())
    now[0] = get_trading_session(now[0].date()).exit_time
    original = api.place_order

    def exit_lost(account, orders):
        item, = orders
        original(account, orders)
        api.details[item["client_order_id"]] = dict(item, total_quantity=item["quantity"], status="FILLED",
                                                    filled_quantity=10, filled_avg_price="11")
        session.trade_client.account_v2._positions = []
        raise TimeoutError("lost market exit")

    api.place_order = exit_lost
    with pytest.raises(TimeoutError):
        loop._submit_execution_order("TEST", OrderSide.BUY if short else OrderSide.SELL,
                                     10, OrderType.MARKET, LoopSummary(), trading_session="CORE")
    assert loop.performance_store.data["submission_uncertain"]["role"] == "EXIT"
    if restart:
        loop, *_ = fixture(tmp_path, session, now)
    for _ in range(2):
        summary = loop.run_once()
        assert not summary.exits and not any(e.kind == "error" for e in summary.events), summary.events
    trade, = loop.performance_store.data["trades"]
    assert Decimal(trade["realized_pnl_usd"]) == (-10 if short else 10)
    assert len(api.placed) == 2 and not api.canceled


@pytest.mark.parametrize("status,event", [(417, "rejected"), (429, "throttled"), (503, "uncertain")])
def test_intent_terminal_response_and_throttle_survive_restart(tmp_path, status, event):
    loop, session, api, now = fixture(tmp_path)
    api.place_order = lambda *args, **kw: _FakeResponse({}, status)
    with pytest.raises((ValueError, RuntimeError)):
        submit(loop)
    assert [r["event"] for r in events(tmp_path)] == ["intent", event]
    loop, *_ = fixture(tmp_path, session, now)
    assert loop._placement.blocked is (status == 429)
    assert bool(loop.performance_store.data.get("submission_uncertain")) is (status == 503)
    assert bool(loop.performance_store.recovery_ids) is (status == 503)


def test_partial_fill_journal_is_cumulative_and_deduplicated(tmp_path):
    loop, _, api, now = fixture(tmp_path)
    order = submit(loop)
    for quantity in (3, 3, 6, 10, 10):
        now[0] += timedelta(seconds=1)
        order.filled_quantity = quantity
        order.fill_price = Decimal("10.50")
        if quantity == 10:
            order.status = OrderStatus.FILLED
        loop._log_fills(LoopSummary())
    assert [(row["event"], row["filled_quantity"]) for row in events(tmp_path)] == [
        ("intent", 0), ("accepted", 0), ("partial", 3), ("partial", 6), ("filled", 10)]


def test_prior_session_recovered_day_fill_is_overdue_and_ineligible(tmp_path):
    loop, session, api, now = fixture(tmp_path)
    accepted_without_receipt(tmp_path, loop, api, session)
    now[0] += timedelta(days=1)
    loop, *_ = fixture(tmp_path, session, now)
    summary = loop.run_once()
    assert any(e.kind == "submission_reconciled" for e in summary.events), summary.events
    assert loop.performance_store.data["active"]["TEST"]["promotion_eligible"] is False
    exit_order, = summary.exits
    assert exit_order.side is OrderSide.SELL and exit_order.quantity == 10
    assert not loop._daily_trade_limit_reached(summary)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("stale", ["quantity", "price", "missing", "latch"])
def test_restart_rebuilds_exit_plan_from_ledger_without_losing_liquidation(tmp_path, short, stale):
    from dataclasses import replace

    loop, session, api, now = fixture(tmp_path)
    accepted_without_receipt(tmp_path, loop, api, session, short=short)
    assert loop._recover_submission(LoopSummary())
    loop._log_fills(LoopSummary())
    original = loop.exit_plans["TEST"]
    changes = {"quantity": dict(quantity=999), "price": dict(target_price=Decimal("0.04")),
               "latch": dict(liquidation_requested=True, exit_trigger="protection_failure_exit")}
    if stale == "missing":
        loop.state_store.path.write_text("bad")
    else:
        loop.state_store.save({"TEST": replace(original, **changes[stale])})
    restarted, *_ = fixture(tmp_path, session, now)
    plan = restarted.exit_plans["TEST"]
    assert plan.quantity == 10 and plan.target_price == original.target_price
    assert plan.liquidation_requested is (stale == "latch")
    if stale == "latch":
        assert plan.exit_trigger == "protection_failure_exit"


def test_unconfirmed_recovery_cannot_cross_accounts(tmp_path):
    loop, session, api, now = fixture(tmp_path)
    accepted_without_receipt(tmp_path, loop, api, session)
    loop.broker._resolved_account_id = "other"
    assert not loop._recover_submission(LoopSummary())
    assert loop.protection_urgent and not loop.performance_store.data["fills"]


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("restart", [False, True])
def test_partial_close_and_lost_receipt_never_resell_an_executed_share(tmp_path, short, restart):
    loop, session, api, now = fixture(tmp_path)
    accepted_without_receipt(tmp_path, loop, api, session, short=short)
    assert loop._recover_submission(LoopSummary())
    loop._log_fills(LoopSummary())
    now[0] = get_trading_session(now[0].date()).exit_time
    original = api.place_order

    def lost(account, orders):
        item, = orders
        original(account, orders)
        api.details[item["client_order_id"]] = dict(item, total_quantity=item["quantity"], status="CANCELED",
                                                   filled_quantity=4, filled_avg_price="10")
        session.trade_client.account_v2._positions[0]["quantity"] = -6 if short else 6
        raise TimeoutError()

    api.place_order = lost
    first = loop.run_once()
    assert loop.protection_urgent and not loop._consecutive_errors
    assert any(e.kind == "order_submission_uncertain" for e in first.events)
    api.place_order = original
    if restart:
        loop, *_ = fixture(tmp_path, session, now)
    now[0] += timedelta(seconds=1)
    summary = loop.run_once()
    assert any(e.kind == "submission_reconciled" for e in summary.events), summary.events
    assert loop.performance_store.data["active"]["TEST"]["exit_trigger"] == "closing_minute"
    assert len(api.placed) == 3 and api.placed[-1][1][0]["quantity"] == "6"
    assert len(summary.exits) == 1 and summary.exits[0].quantity == 6
