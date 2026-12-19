"""Paper-account placement pressure must never suspend the price watchdog."""
import logging
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from types import SimpleNamespace

import pytest

from god_help_tradebot.broker import OrderRateLimit, _check_order_throttle, is_placement_throttle
from god_help_tradebot.monitor import MonitorLoop
from god_help_tradebot.paper import OrderType, PaperBroker
from god_help_tradebot.placement import retry_delay
from god_help_tradebot.runner import _log_events, _poll_interval
from god_help_tradebot.state import EquityPerformanceStore
from test_exits import add_chunk, assert_bracketed, closed, held, legs


def throttle(broker, count=2):
    calls = []
    place = broker.submit_position_bracket

    def limited(*args, **kwargs):
        calls.append(args)
        if len(calls) <= count:
            raise RuntimeError("HTTP Status: 429, Code: TOO_MANY_REQUESTS")
        return place(*args, **kwargs)

    broker.submit_position_bracket = limited
    return calls


@pytest.mark.parametrize("short,fallback,price,trigger", [
    (False, False, 90, "stop_loss_order"), (True, False, 110, "stop_loss_order"),
    (False, True, 98, "stop_loss_order"), (True, True, 102, "stop_loss_order"),
    (False, False, 130, "take_profit_order"), (True, False, 70, "take_profit_order"),
    (False, True, 104, "take_profit_order"), (True, True, 96, "take_profit_order"),
])
def test_two_throttles_do_not_miss_a_transient_touch(tmp_path, short, fallback, price, trigger, caplog):
    broker = PaperBroker(10000)
    calls = throttle(broker)
    events = []
    loop, broker, ledger, now, quote = held(tmp_path, broker=broker, short=short, fallback=fallback, events=events)
    assert loop.protection_urgent and not loop._rate_limit_backoff_active
    assert any(e.kind == "protection_gap" for e in events)
    assert _poll_interval(loop, loop.config, 60) <= 2.5
    for seconds in (1, 3):
        now[0] += timedelta(seconds=seconds)
        broker.process_quote(quote(price, age=31))
        assert not loop.run_once().exits
        assert not loop.exit_plans["TEST"].liquidation_requested
        assert len(calls) == 1
    assert _poll_interval(loop, loop.config, 60) == 1
    now[0] += timedelta(seconds=1)
    broker.process_quote(quote(100))
    second = loop.run_once()
    _log_events(logging.getLogger("test-gap"), second, 0)
    assert any(r.levelno == logging.CRITICAL and "10 shares" in r.message for r in caplog.records)
    assert ledger.data["placement_cooldown"]["retry_at"] == now[0].timestamp() + 10
    now[0] += timedelta(seconds=1)
    broker.process_quote(quote(price))
    assert not loop.run_once().exits
    assert loop.exit_plans["TEST"].exit_trigger == trigger
    now[0] += timedelta(seconds=9)
    broker.process_quote(quote(100))
    result = loop.run_once()
    assert len(result.exits) == 1 and result.exits[0].order_type is OrderType.MARKET
    assert result.exits[0].quantity == 10 and len(calls) == 2
    assert "placement_cooldown" not in EquityPerformanceStore(ledger.path, "test-account").data
    broker.process_quote(quote(100))
    assert not loop.run_once().exits and closed(broker, ledger)
    assert not loop.protection_urgent


def test_restart_respects_deadline_and_unverified_orders(tmp_path):
    broker = PaperBroker(10000)
    calls = throttle(broker, 1)
    loop, broker, ledger, now, quote = held(tmp_path, broker=broker)
    ledger = EquityPerformanceStore(ledger.path, "test-account")
    loop = MonitorLoop(broker, loop.config, performance_store=ledger, state_store=loop.state_store,
                       now_provider=lambda: now[0], allow_entries=False)
    verifies = []

    def verify(*, allowed_client_order_ids):
        verifies.append(allowed_client_order_ids)
        if len(verifies) == 1:
            raise RuntimeError("unrecognized open order")

    broker.assert_no_remote_open_orders = verify
    loop.run_once()
    assert loop.protection_urgent and not verifies and len(calls) == 1
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(100))
    assert any(e.kind == "placement_unverified" for e in loop.run_once().events)
    assert len(calls) == 1 and not ledger.data["orders"]
    now[0] += timedelta(seconds=10)
    broker.process_quote(quote(100))
    result = loop.run_once()
    assert any(e.kind == "protection_restored" for e in result.events)
    assert len(verifies) == len(calls) == 2
    assert_bracketed(loop, broker)
    assert "placement_cooldown" not in EquityPerformanceStore(ledger.path, "test-account").data


@pytest.mark.parametrize("short,basis,price", [(False, 110, 98), (True, 90, 100)])
def test_new_fill_own_stop_latches_at_retry_and_preserves_earlier_pair(tmp_path, short, basis, price):
    loop, broker, ledger, now, quote = held(tmp_path, short=short)
    first = legs(loop)
    calls = throttle(broker, 1)
    add_chunk(loop, broker, ledger, 3, short=short)
    broker.process_quote(quote(basis))
    loop.run_once()
    assert legs(loop) == first and len(calls) == 1
    now[0] += timedelta(seconds=5)
    broker.process_quote(quote(price))
    result = loop.run_once()
    assert len(calls) == 1 and not any(legs(loop))
    assert len(result.exits) == 1 and result.exits[0].quantity == 13
    assert loop.exit_plans["TEST"].exit_trigger == "stop_loss_order"


def test_throttled_market_exit_never_bypasses_placement_deadline(tmp_path):
    loop, broker, ledger, now, quote = held(tmp_path)
    now[0] = now[0].replace(hour=15, minute=59)
    original = broker.submit_order
    calls = []

    def limited(*args, **kwargs):
        calls.append(args)
        if len(calls) == 1:
            raise OrderRateLimit({"Retry-After": "12"})
        return original(*args, **kwargs)

    broker.submit_order = limited
    assert not loop.run_once().exits
    assert len(calls) == 1 and not ledger.data.get("submission_uncertain")
    now[0] += timedelta(seconds=11)
    assert not loop.run_once().exits and len(calls) == 1
    now[0] += timedelta(seconds=1)
    assert len(loop.run_once().exits) == 1 and len(calls) == 2


def test_throttle_status_and_retry_after_do_not_need_a_json_body():
    now = datetime(2026, 12, 17, 14, 31, tzinfo=timezone.utc)
    later = format_datetime(now + timedelta(seconds=73), usegmt=True)
    with pytest.raises(OrderRateLimit) as caught:
        _check_order_throttle(SimpleNamespace(status_code=429, headers={"Retry-After": later}))
    assert retry_delay(caught.value, 1, now) == 73
    assert is_placement_throttle(caught.value)
    assert not is_placement_throttle(TimeoutError("HTTP Status: 429"))
    assert not is_placement_throttle(RuntimeError("HTTP 502, Code: TOO_MANY_REQUESTS"))
    assert [retry_delay(RuntimeError(), i, now) for i in range(1, 8)] == [5, 10, 20, 40, 60, 60, 60]


@pytest.mark.parametrize("short,price", [(False, 97), (True, 103)])
def test_account_throttle_latches_stop_without_using_unverified_holdings(tmp_path, short, price):
    broker = PaperBroker(10000)
    calls = throttle(broker, count=1)
    loop, broker, ledger, now, quote = held(tmp_path, broker=broker, short=short, fallback=True)
    read_positions = broker.get_positions
    attempts = []

    def limited():
        attempts.append(now[0])
        if len(attempts) == 1:
            raise RuntimeError("HTTP 429, Code: TOO_MANY_REQUESTS")
        return read_positions()

    broker.get_positions = limited
    now[0] += timedelta(seconds=1)
    broker.process_quote(quote(100))
    loop.run_once()
    assert loop._account_retry_at and loop.protection_urgent
    now[0] += timedelta(seconds=2)
    broker.process_quote(quote(price))
    during = loop.run_once()
    assert loop.exit_plans["TEST"].exit_trigger == "stop_loss_order"
    assert not during.exits and len(attempts) == len(calls) == 1
    now[0] += timedelta(seconds=4)
    broker.process_quote(quote(100))
    assert loop.run_once().exits and len(calls) == 1
    now[0] += timedelta(seconds=1)
    broker.process_quote(quote(100))
    loop.run_once()
    assert not ledger.data["active"]
