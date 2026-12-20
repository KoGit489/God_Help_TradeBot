"""Attribute a repair only to an early launch, its child exit and independently checked outputs."""
from __future__ import annotations

from datetime import datetime
import os
import re

from .maintenance_io import age, fresh, maybe, save
from .schedule import EASTERN

TOKEN = "TRADEBOT_REPAIR_ID"
MAX_WAIT = 900
BAD = {"error", "failed", "invalid", "worker_already_running", "time_budget_exceeded"}


def token(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) is not None


def worker_environment(worker, clock):
    """Consume once. A job reaching its normal due time is ineligible for credit."""
    ticket = getattr(worker, "_maintenance_ticket", None)
    worker._maintenance_ticket = None
    if ticket is not None and clock < ticket[1] and token(ticket[0]):
        return {TOKEN: ticket[0]}
    return {}


def worker_done(root, action, *reports):
    """Run at the end of the actual worker, never in the order process."""
    key = os.environ.get(TOKEN)
    if not token(key):
        return
    try:
        if action == "retry_shadow":
            (live,) = reports
            if (live.get("promotion_eligible") is not False or live.get("impaired") is not False
                    or not live.get("rows")):
                return
            stamps = {"live": live["asof"]}
            statuses = {"live": "ok"}
        elif action == "retry_research":
            research, lab, parallel = reports
            if any(not doc.get("status") or doc["status"] in BAD for doc in reports):
                return
            stamps = dict(research=research["work"]["checked_at"], lab=lab["generated_at"],
                          parallel=parallel["generated_at"])
            statuses = dict(research=research["status"], lab=lab["status"], parallel=parallel["status"])
        else:
            return
        save(root / f"{action}.receipt.json", dict(id=key, pid=os.getpid(), completed=datetime.now(EASTERN).isoformat(),
                                                 stamps=stamps, statuses=statuses), durable=True)
    except (AttributeError, KeyError, OSError, TypeError, ValueError):
        # An incomplete receipt is never proof. Don't fail the real job because of maintenance.
        pass


def output_confirmed(prior, pulse, reports, receipt, now):
    """A timer acceptance, a worker exit or a disappearing symptom alone proves nothing."""
    process = pulse.get("worker")
    if (not isinstance(process, dict) or not token(prior.get("id")) or not token(prior.get("instance"))
            or pulse.get("instance") != prior["instance"] or pulse.get("release") != prior.get("release")
            or process.get("id") != prior["id"] or receipt.get("id") != prior["id"]
            or type(process.get("pid")) is not int or process["pid"] <= 0
            or type(receipt.get("pid")) is not int or receipt["pid"] != process["pid"]
            or type(process.get("exit")) is not int or process["exit"] != 0
            or not fresh(pulse.get("at"), now, 150)
            or not fresh(prior["at"], now, MAX_WAIT)):
        return False
    completed = age(receipt.get("completed"), now)
    accepted = age(process.get("accepted"), now)
    if not 0 <= age(pulse["at"], now) <= completed <= accepted <= age(prior["at"], now):
        return False
    stamps = receipt.get("stamps")
    expected = {"live"} if prior["action"] == "retry_shadow" else {"research", "lab", "parallel"}
    statuses = receipt.get("statuses")
    if (not isinstance(stamps, dict) or set(stamps) != expected
            or not isinstance(statuses, dict) or set(statuses) != expected):
        return False
    for name, stamp in stamps.items():
        doc = reports.get(name, {})
        # A shadow report may already have been superseded by a later healthy one.
        if (not isinstance(doc, dict) or not isinstance(doc.get("status"), str)
                or not doc["status"] or doc["status"] in BAD or statuses[name] != doc["status"]
                or not 0 <= age(doc.get("at"), now) <= age(stamp, now)
                or not completed <= age(stamp, now) <= accepted):
            return False
        if name != "live" and doc["at"] != stamp:
            return False
    return True


def verdict(root, prior, pulse, reports, now, *, clear):
    """Return True only after a second independent healthy check. None means wait."""
    key = prior["action"]
    receipt = maybe(root.parent / "research" / f"{key}.receipt.json")
    if age(prior["at"], now) >= MAX_WAIT or prior.get("contaminated"):
        return False
    proof = clear and output_confirmed(prior, pulse, reports, receipt, now)
    if not proof:
        if "first_good" in prior:
            return False
        return None
    if "first_good" not in prior:
        prior.update(first_good=now.isoformat(), completed=receipt["completed"], proof_pid=receipt["pid"])
        return None
    if (receipt["completed"] != prior["completed"] or receipt["pid"] != prior["proof_pid"]
            or not fresh(prior["first_good"], now, 150)):
        return False
    if age(prior["first_good"], now) >= 45 and age(pulse["at"], now) < age(prior["first_good"], now):
        return True
    return None
