"""Local SDK fault injection for order reconciliation and isolated paper fills."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from god_help_tradebot import broker as wb
from god_help_tradebot.monitor import MonitorLoop
from god_help_tradebot.paper import OrderSide, OrderStatus, OrderType, PaperBroker
from god_help_tradebot.placement import retry_delay
from test_paper import _FakeResponse, _sdk_session, quote


def adapter():
    return wb.WebullSandboxBroker(session=_sdk_session(accounts=[{"account_id": "cfg-1"}]))


@pytest.mark.parametrize("bad", [
    {"side": "SELL"}, {"symbol": "OTHER"}, {"client_order_id": "wrong"},
    {"total_quantity": 20}, {"success": False}, {"error_code": "STALE_REPLY"},
])
def test_contradictory_standalone_fill_never_changes_a_tracked_order(bad):
    broker = adapter()
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    before = replace(order)
    with pytest.raises(RuntimeError, match="reconciliation"):
        broker.apply_order_status(order, dict(status="FILLED", filled_avg_price="3", **bad))
    assert order == before


def test_malformed_stop_update_does_not_poison_the_next_sync():
    broker = adapter()
    order = broker.submit_order("TEST", OrderSide.SELL, 10, OrderType.STOP, stop_price=9)
    api = broker.session.trade_client.order_v3
    row = api.details[order.client_order_id] = dict(status="FILLED", filled_price="8", stop_price="0")
    before = replace(order)
    with pytest.raises(RuntimeError, match="stop price"):
        broker.sync_orders()
    assert order == before
    row.update(status="CANCELED", stop_price="9", filled_quantity="0")
    broker.sync_orders()
    assert order.status is OrderStatus.CANCELED
    assert not order.filled_quantity and order.fill_price is None


@pytest.mark.parametrize("bad", [{"client_order_id": "other"}, {"success": False}, {"error_code": "HTTP 417"}])
def test_contradictory_placement_is_not_retryable(bad):
    broker = adapter()
    broker.session.trade_client.order_v3.place_order = lambda *_: _FakeResponse(bad)
    with pytest.raises(RuntimeError, match="reconciliation") as caught:
        broker.submit_order("TEST", OrderSide.SELL, 5, OrderType.MARKET)
    assert not broker.open_orders()
    assert not MonitorLoop._is_deterministic_rejection(caught.value)
    assert not wb.is_placement_throttle(caught.value)


@pytest.mark.parametrize("status", [417, 429, 503])
@pytest.mark.parametrize("pair", [False, True])
def test_placement_retains_retry_hint_without_forwarding_other_headers(status, pair):
    broker = adapter()
    response = _FakeResponse({"error_code": "OPENAPI_ORDER_RISK_RULE_SHARES"}, status)
    response.headers = {"retry-after": "11", "Sensitive": "private"}
    broker.session.trade_client.order_v3.place_order = lambda *a, **kw: response
    with pytest.raises(RuntimeError) as caught:
        if pair:
            broker.submit_position_bracket("TEST", OrderSide.SELL, 5, take_profit=Decimal("13"), stop_loss=Decimal("9"))
        else:
            broker.submit_order("TEST", OrderSide.SELL, 5, OrderType.MARKET)
    error = caught.value
    assert retry_delay(error, 1, datetime.now(timezone.utc)) == 11
    assert not hasattr(error, "headers") and "private" not in str(error)
    assert MonitorLoop._is_deterministic_rejection(error) is (status == 417)
    assert wb.is_placement_throttle(error) is (status == 429)
    assert wb.is_service_unavailable_error(error) is (status == 503)
    if status == 417:
        assert MonitorLoop._is_quantity_rejection(error)


def test_history_lookup_works_immediately_after_boot_and_refuses_conflicting_matches(monkeypatch):
    now = [3.]
    monkeypatch.setattr(wb, "monotonic", lambda: now[0])
    broker = adapter()
    order = broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    api = broker.session.trade_client.order_v3
    api.details[order.client_order_id] = {"status": "FILLED", "filled_quantity": "10"}
    row = dict(status="FILLED", client_order_id=order.client_order_id, filled_quantity="10", filled_price="3")
    history = [row, dict(row, filled_price="9")]
    calls = []

    def page(*args, **kw):
        calls.append(now[0])
        return _FakeResponse({"orders":history})

    api.get_order_history = page
    broker.sync_orders()
    assert order.fill_price is None and calls == [3.]
    history[1].update(side="SELL")
    broker.sync_orders()
    assert order.fill_price is None and calls == [3.]
    now[0] += 300
    broker.sync_orders()
    assert order.fill_price == Decimal("3") and calls == [3., 303.]


@pytest.mark.parametrize("bad", [{"success": False}, {"error_code": "THROTTLED"}])
def test_api_error_with_embedded_data_cannot_prove_account_is_flat_or_funded(bad):
    broker = adapter()
    api = broker.session.trade_client.account_v2
    api.get_account_position = lambda _: _FakeResponse(dict(bad, data=[]))
    api.get_account_balance = lambda _: _FakeResponse(dict(bad, cash_balance="5000"))
    with pytest.raises(RuntimeError):
        broker.get_positions()
    assert broker.get_buying_power() is None


def test_paper_covers_cannot_report_a_larger_fill_or_open_a_new_long():
    broker = PaperBroker(1000)
    broker.submit_order("TEST", OrderSide.SHORT, 10, OrderType.MARKET)
    broker.process_quote(quote(10, 10, 10))
    first, second, third = [broker.submit_order("TEST", OrderSide.BUY, n, OrderType.MARKET) for n in (3, 9, 2)]
    assert broker.process_quote(quote(9, 9, 9)) == [first, second]
    assert first.filled_quantity == 3 and second.filled_quantity == 7
    assert third.status is OrderStatus.CANCELED and not third.filled_quantity
    assert broker.get_position("TEST").quantity == 0 and broker.cash == 1010 and broker.realized_pnl == 10


@pytest.mark.parametrize("bad", [0, -1, float("nan"), float("inf")])
def test_invalid_limit_prices_never_leave_an_order(bad):
    for broker in (PaperBroker(1000), adapter()):
        with pytest.raises(ValueError):
            broker.submit_order("TEST", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=bad)
    assert not broker.session.trade_client.order_v3.placed


def test_local_price_matches_rounded_payload_and_zero_ticks_are_refused():
    broker = adapter()
    accepted = broker.submit_order("TEST", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=10.019)
    assert accepted.limit_price == Decimal("10.02")
    with pytest.raises(ValueError):
        broker.submit_order("TEST", OrderSide.BUY, 1, OrderType.LIMIT, limit_price=.000001)
    assert len(broker.session.trade_client.order_v3.placed) == 1


@pytest.mark.parametrize("bad", [{"success": False}, {"error_code": "BUSY"}, {"client_order_id": "unrelated"}])
def test_bad_cancel_receipt_is_never_terminal(bad):
    broker = adapter()
    order = broker.submit_order("TEST", OrderSide.SELL, 1, OrderType.MARKET)
    broker.session.trade_client.order_v3.cancel_order = lambda *_: _FakeResponse(bad)
    with pytest.raises(RuntimeError, match="reconciliation"):
        broker.cancel_order(order.order_id)
    assert order.status is OrderStatus.OPEN


@pytest.mark.parametrize("target,stop", [(1.002, 1.001), (1, 0.000001), (float("nan"), 1)])
def test_master_bracket_is_validated_before_submission(target, stop):
    broker = adapter()
    with pytest.raises(ValueError, match="rounding"):
        broker.submit_bracket("TEST", 1, target_price=target, stop_price=stop)
    assert not broker.session.trade_client.order_v3.placed


@pytest.mark.parametrize("valid", [True, False])
def test_master_bracket_validates_combo_acknowledgement(valid):
    broker = adapter()
    if valid:
        assert broker.submit_bracket("TEST", 1, target_price=3, stop_price=2).status is OrderStatus.OPEN
    else:
        broker.session.trade_client.order_v3.place_order = lambda *a, **kw: _FakeResponse(
            {"client_combo_order_id": "unrelated"})
        with pytest.raises(RuntimeError, match="reconciliation"):
            broker.submit_bracket("TEST", 1, target_price=3, stop_price=2)
        assert not broker.open_orders()


def test_invalid_long_pair_cannot_leave_orphaned_stop():
    broker = PaperBroker(100)
    broker.submit_order("TEST", OrderSide.BUY, 10, OrderType.MARKET)
    broker.process_quote(quote(2, 2, 2))
    with pytest.raises(ValueError):
        broker.submit_long_bracket("TEST", 10, 1, -1)
    assert len(broker.orders) == 1
    assert not broker.process_quote(quote(0.8, 0.9, 0.85))
