"""Non-blocking observation of the installed paper loop. Never queries the broker."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from decimal import Decimal
import logging
import os
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Thread
from time import monotonic
from uuid import uuid4

from .maintenance_io import fresh, maybe, save
from .repair_evidence import token
from .schedule import EASTERN, execution_priority, get_trading_session

LOG = logging.getLogger("god_help_tradebot")
# Intentionally independent of the configuration builder and any generated rule.
CONTRACT = {
    "paper_mode": True, "daily_peak_mode": True, "timed_trailing_mode": True,
    "full_account_allocation": True, "position_pct_of_account": 1.0, "allow_shorts": True,
    "allow_fallback": True, "paradox_fallback": False, "fallback_after_minutes": 15,
    "target_pct": .30, "stop_pct": .10, "max_trades_per_day": 1,
    "native_stop_orders": True, "trade_review_enabled": True, "research_enabled": True,
    "spread_cap_enabled": False, "scan_lead_minutes": 30,
}


def contract_violations(config, broker, entries=True) -> list[str]:
    from .exits import FALLBACK_STOP, FALLBACK_TARGET
    faults = [k for k, v in CONTRACT.items()
              if type(getattr(config, k, None)) is not type(v) or getattr(config, k) != v]
    if (FALLBACK_TARGET, FALLBACK_STOP) != (Decimal(".04"), Decimal(".02")):
        faults.append("fallback_bracket")
    if not entries:
        faults.append("daily_attempt")
    if getattr(broker, "sandbox_mode", None) is not True or getattr(broker, "live_mode", None) is not False:
        faults.append("paper_endpoint")
    return faults


def capture_account(loop, positions) -> None:
    # Capture the holdings at the same point as the order sync. The ledger
    # may change later in the poll. Suppress transient mismatches in that case.
    loop._observed_account = (loop._now().isoformat(),
                              {s: p.quantity for s, p in positions.items() if p.quantity})


def snapshot(loop, now, polls, entries):
    ledger = loop.performance_store.data
    asof, positions = getattr(loop, "_observed_account", (None, {}))
    orders = {}
    for order in reversed(loop.broker._orders.values()):
        if len(orders) >= 256:
            break
        orders[loop.performance_store.key(order)] = {
            "symbol": order.symbol, "side": order.side.value, "quantity": order.quantity,
            "status": order.broker_status, "filled_quantity": order.filled_quantity,
            "fill_price": str(order.fill_price) if order.fill_price is not None else None,
        }
    transition = bool(loop.protection_urgent or loop._account_recovery_required or loop._consecutive_errors
                      or ledger.get("submission_uncertain") or loop._pending_exits or ledger.get("allocation"))
    return {
        "at": now.isoformat(), "polls": polls,
        "contract": contract_violations(loop.config, loop.broker, entries),
        "errors": loop._consecutive_errors, "account_recovery": loop._account_recovery_required,
        "backoff": bool(loop._rate_limit_backoff_active or loop._service_unavailable_backoff_active),
        "protection_urgent": bool(loop.protection_urgent),
        "broker": {"asof": asof, "positions": positions, "orders": orders, "transition": transition},
    }


def apply_request(request, now, research, shadow):
    """A request may advance one existing timer. It cannot start processes or set trading parameters."""
    if not fresh(request.get("at"), now, 180) or execution_priority(now):
        return False
    session = get_trading_session(now.date())
    if session and session.market_open - timedelta(hours=1) <= now < session.market_close + timedelta(minutes=30):
        if request.get("action") != "retry_shadow":
            return False
    if request.get("action") == "retry_research" and research is not None:
        if research.process is None:
            research.next_launch = 0
            return True
    if request.get("action") == "retry_shadow" and shadow is not None:
        if session and session.market_open <= now < session.market_close and shadow.process is None:
            # Never start downloads or sidestep the pause marker.
            shadow.next_check = 0
            shadow.stamp = None
            return True
    return False


def pending_request(root, status, instance, release, now):
    """A request is consumable only by the designated process for a still-open warning."""
    if (not release or status.get("instance") != instance or status.get("release") != release
            or status.get("critical") != [] or not fresh(status.get("at"), now, 150)):
        return {}
    req = maybe(root / "request.json")
    if (req.get("instance") != instance or req.get("release") != release or not token(req.get("id"))
            or not isinstance(req.get("code"), str) or req["code"] not in status.get("alerts", [])
            or not fresh(req.get("at"), now, 180)):
        return {}
    state = maybe(root / "state.json")
    if (state.get("last_request") != req["at"] or type(state.get("requests")) is not int
            or not 1 <= state["requests"] <= 3 or state.get("pending", {}).get(req["code"]) != req):
        return {}
    return req


class PaperPulse:
    """One coalescing daemon writer. A stalled disk cannot stall order protection."""

    def __init__(self, root: Path):
        self.root = root
        self.instance = uuid4().hex
        self.release = os.environ.get("TRADEBOT_RELEASE")
        self.worker = None
        self.child = None
        self.receipt = {}
        self.queue = Queue(maxsize=1)
        self.events = Counter()
        self.next = 0
        self.block_promotion = True
        self.request = {}
        self.last_action = 0
        self.accepted = None
        self.last_status = None
        self.thread = Thread(target=self._write, daemon=True, name="paper-health")
        self.thread.start()

    def _write(self):
        while True:
            row = self.queue.get()
            if row is None:
                return
            try:
                save(self.root / "pulse.json", row)
                now = datetime.now(EASTERN)
                status = maybe(self.root / "status.json")
                self.last_status = status.get("at")
                self.block_promotion = not (fresh(self.last_status, now, 300)
                                            and self.release and self.release == status.get("release")
                                            and status.get("instance") == self.instance
                                            and status.get("promotion_checks") is True)
                self.request = pending_request(self.root, status, self.instance, self.release, now)
            except Exception as error:
                self.request = {}
                self.block_promotion = True
                LOG.warning("[maintenance_gap] pulse unavailable (%s)", type(error).__name__)

    def ready(self, now):
        return not self.block_promotion and fresh(self.last_status, now, 300)

    def _advance(self, now, clock, research, shadow):
        request = self.request
        if not request or self.receipt.get("id") == request.get("id"):
            return False
        hourly = request["action"] == "retry_research"
        worker = research if hourly else shadow
        if worker is None:
            return False
        due = worker.next_launch if hourly else worker.next_check
        if clock >= due or not apply_request(request, now, research, shadow):
            return False
        worker._maintenance_ticket = request["id"], due
        self.worker = worker
        self.child = None
        self.accepted = request["at"]
        self.receipt = dict(id=request["id"], accepted=now.isoformat())
        return True

    def _track_worker(self):
        # Keep the exact Popen through its normal reaping. No I/O or waits here.
        if self.worker is not None and self.worker.process is not None:
            self.child, self.worker = self.worker.process, None
        if self.child is not None and self.child.returncode is not None:
            self.receipt.update(pid=self.child.pid, exit=self.child.returncode)
            self.child = None

    def observe(self, loop, summary, seen, entries, research, shadow, deferred, elapsed):
        try:
            self._track_worker()
            for event in summary.events[seen:]:
                self.events[event.kind] += 1
            clock = monotonic()
            if clock < self.next:
                return
            now = loop._now().astimezone(EASTERN)
            self.next = clock + 10
            row = snapshot(loop, now, summary.polls, entries)
            row.update(elapsed_ms=round(1000 * elapsed), events=dict(self.events.most_common(128)))
            if (not deferred and not row["contract"] and not row["broker"]["transition"] and not row["backoff"]
                    and not loop.performance_store.data["active"] and not loop.performance_store.data["orders"]
                    and not loop.performance_store.data.get("paused") and not row["broker"]["positions"]
                    and fresh(row["broker"]["asof"], now, 90)
                    and (not self.last_action or clock - self.last_action >= 900)
                    and self._advance(now, clock, research, shadow)):
                self.last_action = clock
                self.events["maintenance_retry"] += 1
                LOG.info("[maintenance_retry] advanced approved background timer")
            row.update(accepted=self.accepted, worker=self.receipt.copy(),
                       instance=self.instance, release=self.release)
            self.queue.put_nowait(row)
        except Full:
            pass
        except Exception as error:
            LOG.warning("[maintenance_gap] observation unavailable (%s)", type(error).__name__)

    def close(self):
        try:
            self.queue.get_nowait()
        except Empty:
            pass
        try:
            self.queue.put_nowait(None)
        except Full:
            pass
        self.thread.join(timeout=.5)
