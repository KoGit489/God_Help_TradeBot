"""Offline health checks and narrowly scoped repair policy synthesis.

The only programs this module can emit are exact incident -> earlier retry
hints for two existing research jobs. They cannot issue commands, choose paths,
change trading or modify detector thresholds. The supervisor independently
enforces all repair budgets, ownership, timing and safety checks. The caller
serializes run(..., apply=True) with record_outcome under its maintenance lock.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import maintenance_sim as sim
from .maintenance_io import fresh, read
from .repair_evidence import token
from .schedule import EASTERN, replay_calendar


RULES = "offline-maintenance-v2"
TEMPLATES = {"research_stale": "retry_research", "lab_stale": "retry_research",
             "research_failed": "retry_research", "shadow_stale": "retry_shadow",
             "shadow_failed": "retry_shadow"}
TRAIN_DAYS, FORWARD_DAYS = 3, 2
DAILY_PER_CASE, WEEKLY_PER_CASE = 32, 512
MAX_SAVED_PER_CASE = 8
MAX_BYTES = 256 * 1024
ERRORS = (ValueError, TypeError, KeyError, OSError, RecursionError, OverflowError, AttributeError)


def _stamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("naive maintenance clock")
    return parsed.astimezone(EASTERN)


def _encode(payload):
    return json.dumps(payload, allow_nan=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(payload):
    return sha256(_encode(payload)).hexdigest()


def _empty():
    return dict(rules=RULES, tested_at=None, passed=False, programs={}, retired={}, regressions=[])


def _days(values, size):
    if not isinstance(values, list):
        raise ValueError("invalid validation window")
    days = [date.fromisoformat(v) for v in values]
    if days != sorted(set(days)) or len(days) != size:
        raise ValueError("invalid validation dates")
    return days


def _validate(state):
    if (set(state) != set(_empty()) or state["rules"] != RULES or type(state["passed"]) is not bool
            or not isinstance(state["regressions"], list) or not isinstance(state["programs"], dict)
            or not isinstance(state["retired"], dict) or state["programs"] and not state["passed"]):
        raise ValueError("invalid maintenance policy")
    tested = _stamp(state["tested_at"])
    counts = Counter()
    for case, seed in state["regressions"]:
        counts[case] += 1
        if (case not in sim.RECIPES or type(seed) is not int or not 0 <= seed < 2**64
                or counts[case] > MAX_SAVED_PER_CASE):
            raise ValueError("invalid regression recipe")
    for code, retired in state["retired"].items():
        if code not in TEMPLATES:
            raise ValueError("unknown retired policy")
        _stamp(retired)
    for code, program in state["programs"].items():
        if (set(program) != {"action", "training", "proposed", "forward", "last_success"}
                or code not in TEMPLATES or program["action"] != TEMPLATES[code]):
            raise ValueError("unsafe action")
        proposed = _stamp(program["proposed"])
        training = _days(program["training"], TRAIN_DAYS)
        forward = _days(program["forward"], len(program["forward"]))
        last = date.fromisoformat(program["last_success"])
        if (proposed > tested or proposed.date() < training[-1] or len(forward) > FORWARD_DAYS
                or forward and forward[0] <= proposed.date() or last < (forward or training)[-1]
                or last > tested.date()
                or code in state["retired"] and training[0] <= _stamp(state["retired"][code]).date()):
            raise ValueError("noncausal program evidence")


def _directory(root):
    directory = root / "maintenance_lab"
    if root.is_symlink() or directory.is_symlink() or (directory / "state.json").is_symlink():
        raise ValueError("unsafe policy path")
    return directory


def _load(root):
    path = _directory(root) / "state.json"
    if not path.exists():
        if (path.parent / "history").exists():
            raise ValueError("state missing after prior runs")
        return _empty()
    saved = read(path, MAX_BYTES)
    state = saved["state"]
    if saved["digest"] != _digest(state):
        raise ValueError("maintenance state integrity")
    if state.get("rules") == "offline-maintenance-v1":
        # Earlier hints used acceptance alone. Retain detector regressions and
        # history, but require new verified outcomes before enabling any hint.
        _validate(dict(state, rules=RULES))
        state.update(rules=RULES, passed=False, programs={})
    _validate(state)
    return state


def _atomic(path, raw):
    output = NamedTemporaryFile(dir=path.parent, mode="wb", delete=False)
    temporary = Path(output.name)
    try:
        with output as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        temporary.replace(path)
        if os.name == "posix":
            fd = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    finally:
        temporary.unlink(missing_ok=True)


def _save(root, state, at, reason):
    _validate(state)
    directory = _directory(root)
    history = directory / "history"
    if history.is_symlink():
        raise ValueError("unsafe history")
    history.mkdir(parents=True, exist_ok=True)
    record = dict(state=state, digest=_digest(state), at=at.isoformat(), reason=reason)
    raw = _encode(record)
    if len(raw) > MAX_BYTES:
        raise ValueError("oversized maintenance state")
    journal = history / f"{at.date().isoformat()}-{_digest(record)[:20]}.json"
    if journal.is_symlink() or journal.exists() and read(journal, MAX_BYTES) != record:
        raise ValueError("unsafe or conflicting history file")
    if not journal.exists():
        _atomic(journal, raw)
    _atomic(directory / "state.json", raw)


def _authorized(state, now):
    if not state["passed"] or not fresh(state["tested_at"], now, 48 * 3600):
        return {}
    return {code: TEMPLATES[code] for code, program in state["programs"].items()
            if len(program["forward"]) == FORWARD_DAYS
            and (now.date() - date.fromisoformat(program["last_success"])).days <= 30}


def active_rules(root: Path, now: datetime | None = None) -> dict[str, str]:
    """Return hints only while the latest independent self-tests are current."""
    now = now or datetime.now(EASTERN)
    if now.utcoffset() is None:
        return {}
    try:
        return _authorized(_load(root), now.astimezone(EASTERN))
    except ERRORS:
        return {}


def _incident(row):
    if not isinstance(row, dict):
        return None
    code = row.get("code")
    if not isinstance(code, str) or code not in TEMPLATES:
        return None
    outcome = row.get("outcome")
    action = row.get("action")
    if outcome not in ("recovered", "persistent") or action != TEMPLATES[code]:
        return None
    if outcome == "recovered" and (row.get("verified") is not True or not token(row.get("id"))):
        return None
    try:
        return code, _stamp(row.get("at")), outcome
    except ERRORS:
        return None


def _retire(state, code, at):
    state["programs"].pop(code, None)
    state["retired"][code] = at.isoformat()


def record_outcome(root: Path, incident: dict) -> bool:
    """Remove an unsuccessful hint immediately, even between nightly assessments."""
    event = _incident(incident)
    if event is None or event[2] != "persistent":
        return False
    code, when, _ = event
    state = _load(root)
    program = state["programs"].get(code)
    if program and when >= _stamp(program["proposed"]):
        _retire(state, code, when)
        _save(root, state, when, "failed_retry")
        return True
    return False


def _unnecessary(incidents, now):
    """Replay the proposed shorter wait against spontaneous recoveries.

    A warning that cleared unaided between the proposed and normal retry
    times would have cost an unnecessary request. Treat it as a failed trial.
    Ignore ambiguous or incomplete event pairs rather than claiming a win.
    """
    rows = []
    for item in incidents:
        if not isinstance(item, dict):
            continue
        code, outcome = item.get("code"), item.get("outcome")
        if (not isinstance(code, str) or code not in TEMPLATES
                or outcome not in ("detected", "requested", "persistent", "recovered")):
            continue
        try:
            at = _stamp(item.get("at"))
        except ERRORS:
            continue
        if now - timedelta(days=60) <= at <= now:
            rows.append((at, code, outcome, item.get("action") is None and item.get("natural", True) is True))
    open_at = {}
    for at, code, outcome, unaided in sorted(rows, key=lambda r: r[0].timestamp()):
        if outcome == "detected":
            open_at[code] = at
        else:
            start = open_at.pop(code, None)
            if (outcome == "recovered" and unaided and start
                    and 60 <= at.timestamp() - start.timestamp() < 300):
                yield code, at


def _learn(state, incidents, now):
    """Freeze three real recovery dates before counting any subsequent evidence.

    No parameter search. One allowlisted plan per failure class. A failed retry
    spends the evidence for that plan. Recurring failures cannot be trained
    away by duplicating a success many times or replaying an older window.
    """
    recovered = defaultdict(set)
    failed = dict(_unnecessary(incidents, now))
    credited = {}
    for raw in incidents:
        event = _incident(raw)
        if event is None:
            continue
        code, at, outcome = event
        if not now - timedelta(days=60) <= at <= now:
            continue
        if outcome == "persistent":
            if code not in failed or at > failed[code]:
                failed[code] = at
        else:
            # A crash after journal append but before state publication may
            # repeat the same receipt after midnight. Spend the original date once.
            key = raw["id"]
            if key not in credited or at < credited[key][1]:
                credited[key] = (code, at)
    for code, at in credited.values():
        recovered[code].add(at.date())
    changes = []
    for code, action in TEMPLATES.items():
        retired = state["retired"].get(code)
        if code in failed and (not retired or failed[code] > _stamp(retired)):
            if code in state["programs"]:
                changes.append(dict(code=code, change="rollback"))
            _retire(state, code, failed[code])
            retired = state["retired"][code]
        days = sorted(d for d in recovered[code] if not retired or d > _stamp(retired).date())
        program = state["programs"].get(code)
        if not program:
            if len(days) >= TRAIN_DAYS and now.date() - days[-1] <= timedelta(days=30):
                state["programs"][code] = dict(action=action, proposed=now.isoformat(),
                                               training=[d.isoformat() for d in days[-TRAIN_DAYS:]],
                                               forward=[], last_success=days[-1].isoformat())
                changes.append(dict(code=code, change="shadow"))
            continue
        if now.date() - date.fromisoformat(program["last_success"]) > timedelta(days=30):
            _retire(state, code, now)
            changes.append(dict(code=code, change="expired"))
            continue
        proposed = _stamp(program["proposed"]).date()
        forward = set(program["forward"])
        if days:
            program["last_success"] = max(program["last_success"], days[-1].isoformat())
        if len(forward) < FORWARD_DAYS:
            forward.update(day.isoformat() for day in days if day > proposed)
            program["forward"] = sorted(forward)[:FORWARD_DAYS]
            if len(forward) >= FORWARD_DAYS:
                changes.append(dict(code=code, change="activate"))
    return changes


def _seed(day, case):
    # Disjoint cases over successive runs. Fixed for a given date so reruns
    # of a failed experiment cannot shop for a more favorable test bank.
    return int(_digest([RULES, day.isoformat(), case])[:14], 16) * 4


def _program_checks(state, now):
    from .supervisor import ACTION
    # The two independently defined action contracts must still agree.
    if TEMPLATES != ACTION:
        return False
    expected = set()
    for code, program in state["programs"].items():
        if len(program["forward"]) == 2:
            expected.add(code)
    compiled = _authorized(state, now)
    expired = (now.astimezone(timezone.utc) + timedelta(hours=49)).astimezone(EASTERN)
    if set(compiled) != expected or _authorized(state, expired):
        return False
    for code, action in compiled.items():
        if action != ("retry_shadow" if code.startswith("shadow_") else "retry_research"):
            return False
    return True


def _bank(state, now, incidents):
    day = now.date()
    depth = WEEKLY_PER_CASE if day.weekday() == 5 else DAILY_PER_CASE
    saved = state["regressions"]
    known = set(map(tuple, saved))
    previous = len(saved)
    counts = Counter(case for case, _ in saved)

    def remember(case, seed):
        if (case, seed) not in known and counts[case] < MAX_SAVED_PER_CASE:
            known.add((case, seed))
            saved.append([case, seed])
            counts[case] += 1

    # Derive a synthetic reproducer for an observed fault family. Store no
    # raw orders, prices, error strings or identifiers. It is a class-level
    # probe, never a reconstructed trade or a source of promotion evidence.
    for incident in incidents:
        if not isinstance(incident, dict) or incident.get("code") not in sim.FAULTS:
            continue
        try:
            at = _stamp(incident.get("at"))
        except ERRORS:
            continue
        if at <= now:
            code = incident["code"]
            remember(code, _seed(at.date(), "probe-" + code) + at.date().toordinal() % 4)
    replay = list(saved)
    faults = controls = 0
    failures = Counter()
    missing = Counter()
    rejected = Counter()
    examples = {}

    def check(case, seed, *, regression=False):
        try:
            passed = sim.passes(case, seed) is True
        except Exception:
            # An exception in one detector must never count as detection,
            # and must not prevent the other independent probes running.
            passed = False
        if not passed:
            failures[case] += 1
            if not regression:
                (missing if case in sim.FAULTS else rejected)[case] += 1
            examples.setdefault(case, seed)
            remember(case, seed)

    with replay_calendar():
        for case, seed in replay:
            check(case, seed, regression=True)
        for case in sim.RECIPES:
            start = _seed(day, case)
            for i in range(depth):
                check(case, start + i)
            if case in sim.FAULTS:
                faults += depth
            else:
                controls += depth
    return dict(fault_probes=faults, control_probes=controls, regression_probes=len(replay),
                missed_faults=sum(missing.values()), failed_controls=sum(rejected.values()),
                tested=faults + controls + len(replay), failed=sum(failures.values()),
                failures=dict(failures), saved_cases=len(saved), generated_cases=len(saved) - previous,
                examples=examples)


def run(root: Path, now: datetime, incidents: list[dict], *, apply: bool = False) -> dict:
    """Run offline. Only apply=True writes maintenance state. Never writes bot data."""
    if now.utcoffset() is None:
        raise ValueError("aware assessment time required")
    now = now.astimezone(EASTERN)
    try:
        state = _load(root)
        if state["tested_at"] and _stamp(state["tested_at"]) > now:
            raise ValueError("clock regressed")
        metrics = _bank(state, now, incidents)
        state["tested_at"] = now.isoformat()
        state["passed"] = metrics["failed"] == 0
        changes = []
        if state["passed"]:
            changes = _learn(state, incidents, now)
            _validate(state)
            state["passed"] = _program_checks(state, now)
        if not state["passed"]:
            changes = []
            for code in TEMPLATES:
                if code in state["programs"]:
                    changes.append(dict(code=code, change="rollback"))
                _retire(state, code, now)
        if apply:
            _save(root, state, now, "nightly" if state["passed"] else "self_test_failed")
        return dict(status="passed" if state["passed"] else "failed", applied=apply, metrics=metrics,
                    issues=[] if state["passed"] else [dict(code="maintenance_self_test", severity="critical",
                              detail="Offline checker tests failed. Adaptive retry hints disabled.")],
                    changes=changes, rules=_authorized(state, now) if apply else {},
                    proposals=state["programs"])
    except ERRORS:
        return dict(status="failed", applied=False, metrics={}, changes=[], rules={}, proposals={},
                    issues=[dict(code="maintenance_state", severity="critical",
                                 detail="Could not safely evaluate or persist maintenance evidence.")])
