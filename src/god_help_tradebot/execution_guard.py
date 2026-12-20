"""Paper execution safety helpers. No authority to send, replace or cancel."""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
from dataclasses import replace
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from .broker import WEBULL_ORDER_TYPES, WEBULL_STATUS_MAP
from .paper import OrderStatus


@contextmanager
def exclusive_runner():
    """One paper owner per host namespace, across checkouts and working directories.

    The deployed Linux service uses a kernel-owned abstract name (no stale
    lockfile or lease to steal). Closing the last descriptor releases ownership.
    """
    busy = "Another paper runner may own this account. Startup blocked."
    if sys.platform.startswith("linux"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as owner:
            try:
                owner.bind("\0god-help-tradebot.paper-owner.v1")
            except OSError as exc:
                raise RuntimeError(busy) from exc
            yield
        return
    path = Path(tempfile.gettempdir()) / "god-help-tradebot.paper-owner.v1.lock"
    with path.open("a+b") as owner:
        owner.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(owner.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(busy) from exc
        yield


def sync_directory(path: Path):
    if os.name == "posix":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def append_event(path: Path, key: str, record: dict, event: str, now: datetime, order=None):
    """Write private broker observations. Only the account ledger authorizes recovery."""
    row = dict(record, event=event, at=now.isoformat(), client_order_id=key,
               fallback=record.get("fallback", False),
               filled_quantity=order.filled_quantity if order else 0,
               fill_price=str(order.fill_price) if order and order.fill_price is not None else None)
    with open(path, "ab", buffering=0, opener=lambda name, flags: os.open(name, flags, 0o600)) as output:
        line = (json.dumps(row, allow_nan=False) + "\n").encode()
        if output.write(line) != len(line):
            raise OSError("Truncated paper execution event")
        os.fsync(output.fileno())
    sync_directory(path.parent)


def verified_detail(broker, order, row):
    """Require affirmative, complete identity and execution evidence for an unanswered write."""
    if not row or row.get("client_order_id") != order.client_order_id:
        return False
    status = row.get("status")
    if (row.get("symbol") != order.symbol or row.get("side") != order.side.value
            or row.get("order_type") != WEBULL_ORDER_TYPES[order.order_type]
            or row.get("client_combo_order_id") != order.combo_id
            or status not in (*WEBULL_STATUS_MAP, "SUBMITTED", "PARTIAL_FILLED")
            or row.get("time_in_force", order.time_in_force) != order.time_in_force
            or row.get("support_trading_session", order.trading_session) != order.trading_session
            or Decimal(str(row.get("total_quantity", row.get("quantity", -1)))) != order.quantity
            or Decimal(str(row.get("quantity", order.quantity))) != order.quantity
            or row.get("filled_quantity", row.get("filled_qty")) in (None, "")):
        return False
    for field in ("limit_price", "stop_price"):
        expected = getattr(order, field)
        if expected is not None and Decimal(str(row.get(field, -1))) != expected:
            return False
    broker.apply_order_status(order, row)
    if status in ("REJECTED", "FAILED", "SUBMITTED") and order.filled_quantity:
        return False
    return (not order.filled_quantity or order.fill_price is not None) and (
        order.status is not OrderStatus.OPEN or order.filled_quantity < order.quantity)


def holdings_agree(data, pending, positions):
    """Compare account-wide signed quantities after applying only unbooked deltas."""
    expected = {name: (trade["entry_quantity"] - trade["exit_quantity"])
                * (-1 if trade["direction"] == "short" else 1) for name, trade in data["active"].items()}
    for key, order in pending.items():
        record = data["orders"][key]
        delta = order.filled_quantity - data["fills"].get(key, {}).get("quantity", 0)
        before = expected.get(order.symbol, 0)
        if delta < 0 or (delta and order.fill_price is None):
            return False
        signed = delta if order.side.value == "BUY" else -delta
        if record["role"] == "ENTRY":
            if order.side.value == "SELL" or before * signed < 0:
                return False
        elif abs(signed) > abs(before) or before * signed > 0 or order.side.value == "SHORT":
            return False
        expected[order.symbol] = before + signed
    return ({name: qty for name, qty in expected.items() if qty}
            == {name: p.quantity for name, p in positions.items() if p.quantity})


def matches_remote(orders, remote):
    """Require the exact working set when resolving uncertainty. No action on conflicts."""
    if remote.keys() != {key for key, order in orders.items() if order.status is OrderStatus.OPEN}:
        return False
    for key, row in remote.items():
        order = orders[key]
        if (row.get("client_order_id") != key or row.get("symbol", order.symbol) != order.symbol
                or row.get("side", order.side.value) != order.side.value
                or row.get("client_combo_order_id", order.combo_id) != order.combo_id
                or row.get("order_type", WEBULL_ORDER_TYPES[order.order_type]) != WEBULL_ORDER_TYPES[order.order_type]
                or Decimal(str(row.get("total_quantity", order.quantity))) != order.quantity
                or row.get("status") in WEBULL_STATUS_MAP):
            return False
        for field in ("limit_price", "stop_price"):
            if getattr(order, field) is not None and row.get(field) not in (None, ""):
                if Decimal(str(row[field])) != getattr(order, field):
                    return False
    return True


def reconcile(loop):
    """Recover only exact acknowledged orders corroborated by an independent account read.

    Absence (including an empty orders page) never clears a submission.
    No mutation of fills or positions takes place until all identities agree.
    """
    broker, ledger = loop.broker, loop.performance_store
    intent = ledger.data["submission_uncertain"]
    ids = intent.get("ids", [])
    if (not ids or intent.get("client_order_id") != ids[0] or not broker.sandbox_mode or broker.live_mode
            or broker._resolve_account_id() != ledger.data["account_id"]):
        return False
    records = ledger.data["orders"]
    if (len(ids) != len(set(ids)) or len(ids) != (2 if intent.get("combo_id") else 1)
            or any(key not in records or records[key].get("submitted_at") != intent["at"]
                   or records[key].get("combo_id") != intent.get("combo_id")
                   or any(records[key][field] != intent[field] for field in ("role", "side", "quantity", "symbol"))
                   for key in ids)):
        return False
    local = {order.client_order_id: order for order in broker._orders.values() if order.client_order_id in records}
    for key in ids:
        if key not in local:
            local[key] = broker.restore_tracked_order(key, records[key])
    if local.keys() != records.keys():
        return False
    pending = {key: replace(order) for key, order in local.items()}
    remote = broker.remote_open_orders()
    positions = broker.get_positions()
    if getattr(loop, "_maintenance_enabled", False):
        from .paper_health import capture_account
        capture_account(loop, positions)
    details = {}
    for key in ids:
        if key not in details:
            details.update(broker._order_details(key))
    if any(key not in details for key in ids):
        # Disappeared orders are eligible only with a single terminal history
        # record, full identity, exact quantity, price and independent holdings.
        history = broker.history_records(set(ids))
        for key in ids:
            if key in details:
                continue
            matches = (history or {}).get(key, [])
            if len(matches) != 1 or matches[0].get("status") not in WEBULL_STATUS_MAP:
                return False
            details[key] = matches[0]
    for key in ids:
        if not verified_detail(broker, pending[key], details.get(key)):
            return False
    # Independently sync any previously acknowledged siblings without guessing
    # their status from presence or disappearance in the working list.
    for key in pending.keys() - set(ids):
        row = remote.get(key)
        if not row or not row.get("status"):
            row = broker.get_order_status(key)
        if not row or row.get("status") not in (*WEBULL_STATUS_MAP, "SUBMITTED", "PARTIAL_FILLED"):
            return False
        broker.apply_order_status(pending[key], row)
    if not matches_remote(pending, remote) or not holdings_agree(ledger.data, pending, positions):
        return False
    if not holdings_agree(ledger.data, pending, broker.get_positions()):
        return False
    for key, order in pending.items():
        for field in ("status", "broker_status", "filled_quantity", "fill_price", "stop_price", "pending_stop_price"):
            setattr(local[key], field, getattr(order, field))
        if key in ids:
            loop._watch_order(local[key], records[key])
    ledger.submission_result("recovered", loop._now())
    return True
