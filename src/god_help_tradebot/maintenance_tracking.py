"""Follow related symptoms across polls and account for missing observations."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, time
from statistics import median
from uuid import uuid4

from .maintenance_io import age, fresh, maybe
from .repair_evidence import token
from .schedule import EASTERN, get_trading_session

# Group only symptoms with a known common dependency. A group is diagnostic,
# never a claim that a specific root cause has been proven.
GROUPS = {
    "hourly": {"research_failed", "research_stale", "lab_stale", "report_mismatch",
               "replay_version", "lab_epoch", "baseline_invalid", "policy_drift"},
    "companion": {"shadow_failed", "shadow_stale", "shadow_paused", "capture_stale"},
    "execution": {"bot_stale", "poll_recovery", "account_stale", "loop_frozen"},
    "release": {"release_drift", "full_test_gap", "preopen_test_gap", "nightly_gap"},
}


def family(code):
    return next((k for k, group in GROUPS.items() if code in group), code)


def valid_state(state, now, actions):
    """Accept both the original shape and the process-bound format. Never reset a damaged budget."""
    try:
        if (date.fromisoformat(state["day"]) > now.date()
                or type(state["requests"]) is not int or not 0 <= state["requests"] <= 3
                or ("last_request" in state or state["requests"])
                and not 0 <= age(state.get("last_request"), now) < float("inf")
                or any(not isinstance(state.get(k), dict) for k in ("open", "pending", "counts"))
                or len(state["pending"]) > 1):
            return False
        counts = state["counts"]
        if any(type(counts.get(k)) is not int or counts[k] < 0
               for k in ("polls_observed", "fresh_reports", "critical_samples", "max_cycle_ms")):
            return False
        slots = counts.get("checks", {})
        if not isinstance(slots, dict) or any(type(v) is not int or v not in range(4) for v in slots.values()):
            return False
        if "tracking_from" in state and (type(state["tracking_from"]) is not int
                                         or state["tracking_from"] > int(now.timestamp() // 60)):
            return False
        for key, value in state["pending"].items():
            if (key not in actions or value["code"] != key or value["action"] != actions[key]
                    or value["at"] != state["last_request"] or "id" in value and not token(value["id"])):
                return False
        for first in state["open"].values():
            if not 0 <= age(first, now) < float("inf"):
                return False
        for category, group in state.get("incidents", {}).items():
            if (family(group["initial"]) != category or not token(group["id"])
                    or type(group["attempted"]) is not bool or type(group["changes"]) is not int
                    or not 0 <= age(group["opened"], now) < float("inf")
                    or not isinstance(group["symptoms"], list)
                    or any(family(item) != category for item in group["symptoms"])):
                return False
        if "progress" in state and (type(state["progress"]["polls"]) is not int
                                    or not token(state["progress"]["instance"])):
            return False
        return True
    except (KeyError, TypeError, AttributeError, ValueError, OverflowError):
        return False


def progress(state, pulse, now):
    """Require new poll numbers from a process even when timestamps advance."""
    owner = pulse.get("instance")
    if not token(owner) or type(pulse.get("polls")) is not int:
        return False
    prior = state.get("progress", {})
    if owner != prior.get("instance") or pulse["polls"] > prior.get("polls", 0):
        state["progress"] = dict(instance=owner, polls=pulse["polls"], at=now.isoformat())
        return False
    timeout = 360 if pulse.get("backoff") is True else 150
    return pulse["polls"] < prior["polls"] or not fresh(prior.get("at"), now, timeout)


def incidents(state, codes, now, record):
    """Persist one identity as warnings migrate. Wait for a clean family before closing."""
    opened = state.setdefault("open", {})
    pending = state.setdefault("pending", {})
    groups = state.setdefault("incidents", {})
    # On upgrade carry prior timestamps, never use legacy observations as repair proof.
    active = defaultdict(set)
    for code in codes:
        active[family(code)].add(code)
    for name, members in active.items():
        if name not in groups:
            code = min(members)
            groups[name] = dict(id=uuid4().hex, initial=code, opened=opened.get(code, now.isoformat()),
                                changes=0, symptoms=[], attempted=False)
        group = groups[name]
        if not fresh(group.get("last", now.isoformat()), now, 150):
            group["uncertain"] = True
        group["last"] = now.isoformat()
        if members != set(group["symptoms"]):
            if group["symptoms"]:
                group["changes"] += 1
                record(dict(code=group["initial"], outcome="changed", incident=group["id"], family=name,
                            symptoms=sorted(members), action=None))
            group["symptoms"] = sorted(members)
        for code in sorted(members - opened.keys()):
            opened[code] = now.isoformat()
            record(dict(code=code, outcome="detected", action=None, family=name, incident=group["id"]))
    if "inspection_failed" in codes:
        return
    for code in opened.keys() - codes:
        del opened[code]
    for name in groups.keys() - active.keys():
        if any(family(k) == name for k in pending):
            continue
        group = groups.pop(name)
        if not fresh(group.get("last"), now, 150):
            group["uncertain"] = True
        # A market close or gap is not evidence of spontaneous recovery.
        if name == "companion":
            session = get_trading_session(now.date())
            if not session or not session.market_open <= now < session.market_close:
                group["uncertain"] = True
        elapsed = age(group["opened"], now)
        if not 0 <= elapsed < float("inf"):
            continue
        record(dict(code=group["initial"], outcome="closed" if group.get("settled") else "recovered",
                    action=None, family=name, incident=group["id"],
                    natural=not (group["attempted"] or group["changes"] or group.get("uncertain")),
                    elapsed=round(elapsed)))


def comparisons(rows):
    """Descriptive only. A scheduled recovery and a retry are not randomized arms."""
    buckets = defaultdict(lambda: defaultdict(list))
    seen = set()
    for row in rows:
        key = row.get("incident")
        duration = row.get("elapsed")
        if (not isinstance(key, str) or key in seen or type(duration) is not int or duration < 0
                or row.get("outcome") not in ("recovered", "persistent")):
            continue
        if row.get("verified") is True and row["outcome"] == "recovered":
            arm = "verified_retry"
        elif row.get("natural") is True and row["outcome"] == "recovered":
            arm = "unaided"
        elif row.get("action"):
            arm = "unverified_retry"
        else:
            continue
        buckets[row["code"]][arm].append(duration)
        seen.add(key)
    out = {}
    for code, arms in buckets.items():
        controls = [v for v in arms["unaided"] if v >= 300]
        repair = arms["verified_retry"]
        out[code] = dict(unaided=len(arms["unaided"]), unaided_after_five_minutes=len(controls),
                         verified=len(repair), unverified=len(arms["unverified_retry"]),
                         late_unaided_median_seconds=median(controls) if controls else None,
                         verified_median_seconds=median(repair) if repair else None,
                         descriptive_difference_seconds=(median(repair) - median(controls)
                                                         if min(len(controls), len(repair)) >= 3 else None),
                         comparison="observational" if min(len(controls), len(repair)) >= 3 else "insufficient")
    return out


def sample(state, now, healthy, critical):
    """Use absolute minute slots so retries and DST never inflate coverage."""
    slot = int(now.timestamp() // 60)
    state.setdefault("tracking_from", slot)
    counts = state["counts"]
    slots = counts.setdefault("checks", {})
    # A manual rerun cannot erase an earlier failure in the same minute.
    slots[str(slot)] = slots.get(str(slot), 3) & (int(healthy) | (0 if critical else 2))


def coverage(root, now):
    """Seven Eastern dates, beginning at deployment or the start of that window."""
    start = maybe(root / "state.json").get("tracking_from")
    result = dict(expected=0, observed=0, missed=0, fresh=0, critical=0, days=[])
    if type(start) is not int:
        return result
    # Exclude this unfinished minute, including the concurrent nightly timer.
    stop = int(now.timestamp() // 60)
    for offset in reversed(range(7)):
        day = now.date() - timedelta(days=offset)
        midnight = datetime.combine(day, time.min, tzinfo=EASTERN)
        a = max(start, int(midnight.timestamp() // 60))
        b = min(stop, int((midnight + timedelta(days=1)).timestamp() // 60))
        if b <= a:
            continue
        counts = maybe(root / "days" / f"{day}.json").get("checks", {})
        slots = {n: counts[str(n)] for n in range(a, b)
                 if isinstance(counts, dict) and type(counts.get(str(n))) is int and counts[str(n)] in range(4)}
        deadlines = []
        session = get_trading_session(day)
        if session:
            for name, point in (("scan", session.market_open - timedelta(minutes=30)),
                                ("open", session.market_open), ("exit", session.market_close - timedelta(minutes=1))):
                tick = int(point.timestamp() // 60)
                if a <= tick < b and tick not in slots:
                    deadlines.append(name)
        item = dict(expected=b-a, observed=len(slots), missed=b-a-len(slots),
                    fresh=sum(v & 1 for v in slots.values()), critical=sum(v < 2 for v in slots.values()))
        for k, v in item.items():
            result[k] += v
        result["days"].append(dict(date=str(day), missed_deadlines=deadlines, **item))
    return result
