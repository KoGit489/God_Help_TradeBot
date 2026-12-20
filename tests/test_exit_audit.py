"""Forced-exit and restart faults, with synthetic paper orders and no network."""
from datetime import datetime, timedelta

import pytest

from god_help_tradebot.broker import WebullSandboxBroker
from god_help_tradebot.monitor import CANCEL_RESEND_SECONDS, LoopSummary, MonitorLoop
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperOrder
from god_help_tradebot.schedule import EASTERN, get_trading_session
from god_help_tradebot.state import EquityPerformanceStore
from test_exits import closed, held


def restart(loop, broker, ledger, now):
    return MonitorLoop(broker, loop.config, state_store=loop.state_store,
                       performance_store=EquityPerformanceStore(ledger.path, "test-account"),
                       now_provider=lambda: now[0])


def refuse(broker, *, count=1, retry_after=None, failure=None):
    calls = []
    place = broker.submit_order

    def submit(*args, **kwargs):
        calls.append(args)
        if len(calls) <= count:
            if failure is not None:
                raise failure
            error = RuntimeError("HTTP Status: 417, Code: OPENAPI_SIM_REJECTION")
            error.retry_after = retry_after
            raise error
        return place(*args, **kwargs)

    broker.submit_order = submit
    return calls


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("date", [(2026, 11, 27), (2026, 12, 10)])
def test_closing_refusals_back_off_but_allow_confirmed_recovery_before_close(tmp_path, short, fallback, date):
    opened = datetime(*date, 10, 0, tzinfo=EASTERN)
    loop, broker, ledger, now, quote = held(tmp_path, moment=opened, short=short, fallback=fallback)
    start = get_trading_session(opened.date()).exit_time
    calls = refuse(broker, count=2)
    verified = []
    broker.assert_no_remote_open_orders = lambda **kwargs: verified.append(kwargs["allowed_client_order_ids"])
    for second in range(15):
        now[0] = start + timedelta(seconds=second)
        summary = loop.run_once()
        assert not summary.exits and not any(e.kind == "error" for e in summary.events)
        assert len(calls) == 1 + int(second >= 5)
    now[0] = start + timedelta(seconds=15)
    order, = loop.run_once().exits
    assert (order.quantity, order.side, order.order_type) == (
        10, OrderSide.BUY if short else OrderSide.SELL, OrderType.MARKET)
    assert verified == [frozenset(), frozenset()] and len(calls) == 3
    broker.process_quote(quote(100))
    now[0] += timedelta(seconds=1)
    assert not loop.run_once().exits and closed(broker, ledger)
    assert ledger.data["trades"][0]["exit_trigger"] == "closing_minute"


def test_close_recovery_honors_retry_after_across_restart_and_rechecks_orders(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    start = now[0] = get_trading_session(now[0].date()).exit_time
    calls = refuse(broker, retry_after=13)
    verified = []

    def verify(*, allowed_client_order_ids):
        verified.append(allowed_client_order_ids)
        if len(verified) == 1:
            raise RuntimeError("an unexpected remote order is still pending")

    broker.assert_no_remote_open_orders = verify
    assert not loop.run_once().exits
    assert not ledger.data.get("submission_uncertain")
    loop = restart(loop, broker, ledger, now)
    now[0] = start + timedelta(seconds=12)
    assert not loop.run_once().exits and not verified
    now[0] += timedelta(seconds=1)
    assert any(e.kind == "placement_unverified" for e in loop.run_once().events)
    assert len(calls) == 1
    now[0] += timedelta(seconds=10)
    assert len(loop.run_once().exits) == 1 and len(verified) == len(calls) == 2


@pytest.mark.parametrize("failure", ["timeout", "bad_gateway"])
def test_closing_unanswered_order_never_retries_even_after_restart(tmp_path, failure):
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = get_trading_session(now[0].date()).exit_time
    error = TimeoutError("previous HTTP 417") if failure == "timeout" else RuntimeError("previous HTTP 417")
    if failure == "bad_gateway":
        error.status_code = 502
    calls = refuse(broker, failure=error)
    assert not loop.run_once().exits and ledger.data["submission_uncertain"]
    loop = restart(loop, broker, ledger, now)
    now[0] += timedelta(seconds=45)
    assert not loop.run_once().exits and len(calls) == 1


@pytest.mark.parametrize("seconds", [-30, 0])
def test_near_close_quantity_limit_retries_smaller_after_server_delay(tmp_path, seconds):
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = get_trading_session(now[0].date()).exit_time + timedelta(seconds=seconds)
    error = RuntimeError("HTTP Status: 417, Code: OPENAPI_ORDER_RISK_RULE_SHARES")
    error.retry_after = 9
    calls = refuse(broker, failure=error)
    verified = []
    broker.assert_no_remote_open_orders = lambda **kwargs: verified.append(kwargs["allowed_client_order_ids"])
    if seconds < 0:
        loop._request_signal_exit("TEST", broker.get_position("TEST"), loop.exit_plans["TEST"],
                                  "broker_stop_exit", "partial stop", LoopSummary())
    assert not loop.run_once().exits and len(calls) == 1
    now[0] += timedelta(seconds=8)
    assert not loop.run_once().exits and not verified
    now[0] += timedelta(seconds=1)
    order, = loop.run_once().exits
    assert order.quantity == 5 and verified == [frozenset()]
    assert [args[2] for args in calls] == [10, 5]
    broker.process_quote(quote(100))
    now[0] += timedelta(seconds=1)
    remaining, = loop.run_once().exits
    assert remaining.quantity == 5
    broker.process_quote(quote(100))
    assert not loop.run_once().exits and closed(broker, ledger)


def test_quantity_refusal_returning_after_the_bell_cannot_submit_another_order(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    session = get_trading_session(now[0].date())
    now[0] = session.exit_time
    calls = []

    def submit(*args, **kwargs):
        calls.append(args)
        now[0] = session.market_close
        raise RuntimeError("HTTP Status: 417, Code: OPENAPI_ORDER_RISK_RULE_SHARES")

    broker.submit_order = submit
    assert not loop.run_once().exits and len(calls) == 1
    assert not loop.run_once().exits and len(calls) == 1


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("fallback", [False, True])
def test_restart_after_partial_exit_and_last_leg_gone_finishes_residual(tmp_path, short, fallback):
    loop, broker, ledger, now, quote = held(tmp_path, short=short, fallback=fallback)
    assert loop._cancel_protection("TEST", LoopSummary())
    side = OrderSide.BUY if short else OrderSide.SELL
    partial = broker.submit_order("TEST", side, 3, OrderType.MARKET)
    ledger.track_order(partial, "EXIT")
    broker.process_quote(quote(100))
    ledger.record_fill(partial, "EXIT", now[0])
    # The fill was committed, but the plan file still predates the exit request.
    assert not ledger.data["orders"] and not loop.state_store.load()["TEST"].liquidation_requested
    loop = restart(loop, broker, ledger, now)
    order, = loop.run_once().exits
    assert order.side == side and order.quantity == 7
    broker.process_quote(quote(100))
    assert not loop.run_once().exits and closed(broker, loop.performance_store)


def test_missing_position_read_is_rechecked_before_canceling_a_working_bracket(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    working = loop._protection_orders("TEST")
    positions = broker.get_positions
    reads = []

    def view():
        reads.append(True)
        return {} if len(reads) == 1 else positions()

    broker.get_positions = view
    assert not loop.run_once().exits
    assert len(reads) == 2 and loop._protection_orders("TEST") == working
    assert not ledger.data["paused"] and all(o.status is OrderStatus.OPEN for o in working)


@pytest.mark.parametrize("side", [OrderSide.BUY, OrderSide.SELL])
def test_unacknowledged_cancel_retries_only_when_broker_shows_working(tmp_path, side):
    loop, broker, ledger, now, quote = held(tmp_path)
    order = PaperOrder(90, "TEST", side, 2, OrderType.MARKET, client_order_id="check")
    adapter = WebullSandboxBroker.__new__(WebullSandboxBroker)
    loop.broker = adapter
    adapter._orders = {90: order}
    status = ["SUBMITTED"]
    adapter.get_order_status = lambda key: {"status": status[0]}
    cancels = []
    adapter.cancel_order = cancels.append
    summary = LoopSummary()
    assert not loop._cancel_confirmed(90, "TEST", summary)
    assert not loop._cancel_confirmed(90, "TEST", summary)
    now[0] += timedelta(seconds=CANCEL_RESEND_SECONDS)
    status[0] = "PENDING_CANCEL"
    assert not loop._cancel_confirmed(90, "TEST", summary)
    assert cancels == [90]
    status[0] = "SUBMITTED"
    assert not loop._cancel_confirmed(90, "TEST", summary)
    assert cancels == [90, 90] and order.status is OrderStatus.OPEN
    status[0] = "FILLED"
    assert not loop._cancel_confirmed(90, "TEST", summary)
    assert cancels == [90, 90] and order.status is OrderStatus.FILLED
