"""One durable cooldown for the paper account's shared order-placement endpoint.

The polling owner keeps reading fills and quotes during cooldown. A successful
read of remote orders after the deadline is required before another placement.
"""
from __future__ import annotations

from datetime import datetime
from email.utils import parsedate_to_datetime
from math import isfinite
from typing import Any


def retry_delay(error: Exception, attempt: int, now: datetime) -> float:
    delay = min(60, 5 * (2 ** min(4, attempt - 1)))
    values = [getattr(error, "retry_after", None)]
    for source in (error, getattr(error, "response", None)):
        headers = getattr(source, "headers", None)
        if hasattr(headers, "get"):
            values.append(headers.get("Retry-After") or headers.get("retry-after"))
    for value in values:
        if value is None:
            continue
        try:
            seconds = float(value)
        except (ValueError, TypeError, OverflowError):
            try:
                until = parsedate_to_datetime(str(value))
                seconds = (until - now).total_seconds()
            except (ValueError, TypeError, OverflowError):
                continue
        if isfinite(seconds):
            delay = max(delay, seconds)
    return delay


class PlacementCooldown:
    """Shared by entries, brackets, plain stops and exits. Only explicit refusals are retried."""

    def __init__(self, ledger: Any):
        self.ledger = ledger
        self.attempts = 0
        self.retry_at = 0.0
        self.blocked = False
        if ledger is not None and "placement_cooldown" in ledger.data:
            saved = ledger.data["placement_cooldown"]
            if (not isinstance(saved, dict) or type(saved.get("attempts")) is not int or saved["attempts"] < 1
                    or type(saved.get("retry_at")) not in (int, float)
                    or not isfinite(saved["retry_at"]) or saved["retry_at"] <= 0):
                raise RuntimeError("Invalid order-placement cooldown. Reconcile the paper ledger.")
            self.attempts = saved["attempts"]
            self.retry_at = saved["retry_at"]
            self.blocked = True

    def pause(self, error: Exception, now: datetime, *, save=True) -> float:
        self.attempts += 1
        delay = retry_delay(error, self.attempts, now)
        self.retry_at = now.timestamp() + delay
        self.blocked = True
        if self.ledger is not None:
            self.ledger.data["placement_cooldown"] = {"attempts": self.attempts, "retry_at": self.retry_at}
            if save:
                self.ledger.save()
        return delay

    def reconcile(self, broker: Any, now: datetime) -> bool:
        if not self.blocked or now.timestamp() < self.retry_at:
            return False
        # Only the in-memory simulator has no remote order page. Webull must
        # account for every working order, including previously confirmed pairs.
        verify = getattr(broker, "assert_no_remote_open_orders", None)
        if verify is not None:
            verify(allowed_client_order_ids=self.ledger.recovery_ids)
        self.blocked = False
        return True

    def accepted(self) -> None:
        if not self.attempts:
            return
        self.attempts = 0
        if self.ledger is not None:
            # Saved with the normal acknowledgement or order-tracking write.
            self.ledger.data.pop("placement_cooldown", None)
