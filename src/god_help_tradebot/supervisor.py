"""Independent paper service checks. This process has no broker, network or trade authority."""
from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
import hashlib
import json
import logging
from pathlib import Path
import re
import shutil
from uuid import uuid4

from .maintenance_io import MiB, age, fresh, maybe, save
from . import maintenance_tracking as tracking
from .repair_evidence import token, verdict
from .schedule import EASTERN, execution_priority, get_trading_session

LOG = logging.getLogger("god_help_tradebot")
LOGS = ("bot.log", "win_rate.log", "fallback.log", "top_mover.log", "top3_mover.log",
        "strategy_lab.log", "research/worker.log")
ACTION = {"research_failed": "retry_research", "research_stale": "retry_research",
          "lab_stale": "retry_research", "shadow_failed": "retry_shadow", "shadow_stale": "retry_shadow"}
STANDARDS = {"max_errors": 0, "max_stale_seconds": 150, "max_backoff_seconds": 360,
             "min_research_fresh_pct": 99, "min_complete_capture_pct": 99,
             "required_regression_pass_pct": 100, "required_critical_detection_pct": 100}


def issue(code, detail, severity="warning"):
    return dict(code=code, severity=severity, detail=detail)


def pulse_issues(pulse, now):
    issues = []
    timeout = STANDARDS["max_backoff_seconds" if pulse.get("backoff") is True else "max_stale_seconds"]
    if not fresh(pulse.get("at"), now, timeout) or type(pulse.get("polls")) is not int or pulse["polls"] < 1:
        issues.append(issue("bot_stale", "No timely completed poll", "critical"))
    if pulse.get("contract") != []:
        issues.append(issue("contract_drift", "Protected paper policy is missing or changed", "critical"))
    if pulse.get("protection_urgent"):
        issues.append(issue("protection_urgent", "Protection needs immediate reconciliation", "critical"))
    if pulse.get("account_recovery") or pulse.get("errors") != 0:
        issues.append(issue("poll_recovery", "Broker or loop recovery underway"))
    return issues


def object_of(value):
    return value if isinstance(value, dict) else {}


def reports(base, now):
    from .research import EXECUTION_RULES, POLICY, fixed_fingerprint, _config_from
    from .config import STRATEGY_EPOCH
    from .paper_health import CONTRACT

    root = base / "research"
    findings, metrics = [], {}
    try:
        active = _config_from(maybe(root / "active-baseline.json"))
        fingerprint = fixed_fingerprint(active)
        if any(type(getattr(active, k)) is not type(v) or getattr(active, k) != v for k, v in CONTRACT.items()):
            raise ValueError
    except (TypeError, AttributeError, KeyError, ValueError, OverflowError):
        fingerprint = None
        findings.append(issue("baseline_invalid", "Protected configuration invalid", "critical"))
    if maybe(root / "policy.json") != POLICY:
        findings.append(issue("policy_drift", "Research policy differs from installed rules", "critical"))
    for label, name in (("research", "report"), ("lab", "strategy-lab"), ("parallel", "shadow/summary")):
        doc = maybe(root / (name + ".json"), 16 * MiB)
        stamp = object_of(doc.get("work")).get("checked_at") if label == "research" else doc.get("generated_at")
        metrics[label] = {"status": str(doc.get("status", "missing"))[:48], "at": stamp if isinstance(stamp, str) else None}
        if not fresh(stamp, now, 5400):
            code = "research_stale" if label == "parallel" else label + "_stale"
            findings.append(issue(code, label + " missing, invalid or over 90 minutes old"))
        if not doc:
            continue
        if label != "parallel" and (not fingerprint or doc.get("fixed_fingerprint") != fingerprint):
            findings.append(issue("report_mismatch", label + " has different fixed settings", "critical"))
        if label == "research":
            if doc.get("execution_rules") != EXECUTION_RULES:
                findings.append(issue("replay_version", "Inactive replay rules in report", "critical"))
            recorded = object_of(doc.get("recorded"))
            metrics[label].update(eligible=recorded.get("eligible_days"), required=recorded.get("required_eligible_days"))
        if label == "lab":
            if doc.get("strategy_epoch") != STRATEGY_EPOCH:
                findings.append(issue("lab_epoch", "Strategy lab uses another epoch", "critical"))
            metrics[label].update(stress=len(doc.get("stress") or []),
                                  blockers=[str(v)[:64] for v in (doc.get("blockers") or [])[:10]])
        if label == "parallel" and doc.get("pending_days"):
            findings.append(issue("shadow_backlog", "Archived shadow sessions awaiting processing"))
        if label == "parallel" and fresh(stamp, now, 5400):
            learning = object_of(doc.get("adaptive_learning"))
            if "signal_learning" in doc:
                metrics[label]["learning"] = learning.get("status", "missing")
                for tier in ("main", "fallback"):
                    audit = object_of(object_of(learning.get("tiers")).get(tier))
                    signals = object_of(object_of(doc.get("signal_learning")).get(tier))
                    sealed = object_of(signals.get("coverage")).get("sealed_sessions")
                    manifest = audit.get("manifest")
                    if audit.get("status") == "processing":
                        findings.append(issue("learning_pending", tier+" learning pass needs another cycle", "info"))
                    elif (learning.get("promotion_eligible") is not False or audit.get("status") != "collecting"
                          or audit.get("promotion_eligible") is not False or not isinstance(manifest, list)
                          or type(sealed) is not int or len(manifest) != sealed):
                        findings.append(issue("learning_unverified", tier+" learning journal is incomplete or invalid"))
                    elif object_of(audit.get("watchdog")).get("decision") != "clear":
                        findings.append(issue("learning_guard", tier+" adaptive ranking withheld"))
            for key in ("capture_archive", "history_recovery"):
                if object_of(doc.get(key)).get("status") in ("invalid", "low_space"):
                    findings.append(issue("archive_unverified", key+" needs inspection"))
        if label == "parallel" and fresh(stamp, now, 5400) and "selection_diagnostics" in doc:
            diagnostics = object_of(doc["selection_diagnostics"])
            if diagnostics.get("promotion_eligible") is not False or diagnostics.get("status") not in (
                    "collecting", "observed", "waiting_for_inputs", "deferred"):
                findings.append(issue("selection_unverified", "Optional selection diagnostics need inspection"))
            else:
                metrics[label]["selection"] = diagnostics["status"]
                if diagnostics["status"] == "deferred":
                    findings.append(issue("selection_deferred", "Optional diagnostics ran out of time", "info"))
                watched = diagnostics.get("watch")
                if isinstance(watched, list):
                    groups = [k for k in ("main_long", "main_short", "fallback_long", "fallback_short") if k in watched]
                    metrics[label]["watch"] = groups
                    if groups:
                        findings.append(issue("selection_watch", "Recent paper deterioration in " + ", ".join(groups),
                                              "info"))
        if doc.get("status") in ("blocked_data", "incomplete_evidence", "waiting_for_data"):
            findings.append(issue("evidence_pending", label + " awaiting eligible observations", "info"))
        if doc.get("status") in ("error", "failed") or not doc.get("status"):
            findings.append(issue("research_failed", label + " pass failed"))
    if any((root / name).exists() for name in ("error.json", "strategy-lab-error.json")):
        findings.append(issue("research_failed", "Research error artifact requires a clean rerun"))
    session = get_trading_session(now.date())
    if session and session.market_open + timedelta(minutes=10) < now < session.market_close:
        from .capture_audit import health
        writer = health(base / "data", now)
        metrics["learning_capture"] = writer["status"]
        if writer["status"] == "degraded":
            findings.append(issue("learning_capture", "Observation gaps: "+", ".join(writer["issues"])[:128]))
        if (root / "shadow" / "pause").exists():
            findings.append(issue("shadow_paused", "Manual pause respected"))
        else:
            tape = base / "data" / "shadow" / f"{now.date()}.jsonl"
            if not tape.is_file() or now.timestamp() - tape.stat().st_mtime > 600:
                findings.append(issue("capture_stale", "No recent shadow observations, check feed and roster"))
            else:
                live = maybe(root / "shadow/current.json", 16 * MiB)
                metrics["live"] = dict(at=live.get("asof"), status=(
                    "ok" if live.get("impaired") is False and live.get("rows")
                    and live.get("promotion_eligible") is False else "invalid"))
                if live.get("status") in ("failed", "error"):
                    findings.append(issue("shadow_failed", "Live companion needs recovery"))
                elif not fresh(live.get("asof"), now, 600):
                    findings.append(issue("shadow_stale", "Live companion behind current tape"))
    return findings, metrics


def history(root, now, days=60):
    rows = []
    for offset in range(days):
        path = root / "journal" / f"{now.date() - timedelta(days=offset)}.jsonl"
        if not path.is_file() or path.is_symlink():
            continue
        with path.open("rb") as f:
            if path.stat().st_size > MiB:
                f.seek(-MiB, 2)
                f.readline()
            for line in f:
                try:
                    row = json.loads(line)
                    if (isinstance(row, dict) and isinstance(row.get("code"), str)
                            and re.fullmatch(r"[a-z0-9_]{1,64}", row["code"])
                            and row.get("outcome") in ("detected", "changed", "closed", "requested", "persistent",
                                                       "recovered", "rule_reverted")
                            and row.get("action") in (None, "retry_shadow", "retry_research")
                            and fresh(row.get("at"), now, days * 86400)):
                        rows.append(row)
                except (ValueError, RecursionError):
                    continue
    return sorted(rows, key=lambda row: -age(row["at"], now))[-20000:]


def record(root, row, now):
    path = root / "journal" / f"{now.date()}.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("unsafe journal destination")
    with path.open("a", encoding="utf8") as f:
        f.write(json.dumps(dict(row, at=now.isoformat()), allow_nan=False) + "\n")


def repair(root, now, codes, state, pulse, ledger, reports=None):
    """Back off, cap attempts and verify the underlying output, even across restarts."""
    from .maintenance_lab import active_rules, record_outcome
    start = now.isoformat()
    pending = state.setdefault("pending", {})
    session = get_trading_session(now.date())
    in_session = session and session.market_open <= now < session.market_close
    allowed = (not execution_priority(now) and not pulse.get("backoff")
               and not any(ledger.get(k) for k in ("paused", "submission_uncertain", "active", "orders", "allocation"))
               and not (codes & {"bot_stale", "contract_drift", "policy_drift", "ledger_missing", "poll_recovery",
                                  "protection_urgent", "inspection_failed", "baseline_invalid", "account_stale", "loop_frozen"}))
    for code, prior in list(pending.items()):
        if pulse.get("accepted") == prior["at"]:
            prior["accepted"] = True
        category = tracking.family(code)
        group = state.get("incidents", {}).get(category, {})
        symptoms = codes & tracking.GROUPS[category]
        shadow_off = prior["action"] == "retry_shadow" and not in_session
        if (symptoms - set(prior.get("symptoms", [code])) or shadow_off
                or pulse.get("instance") != prior.get("instance")):
            prior["contaminated"] = True
        success = verdict(root, prior, pulse, reports or {}, now, clear=not symptoms)
        accepted = bool(prior.get("accepted"))
        unaided = not accepted and not symptoms and not prior.get("contaminated")
        if success is None and not unaided:
            continue
        # An unaccepted request may have cleared spontaneously. It can never train a rule.
        verified = success is True and accepted
        row = dict(code=code, at=start, action=prior["action"] if accepted else None, verified=verified,
                   incident=prior.get("incident"), family=category, id=prior.get("id"), natural=False,
                   elapsed=round(age(group.get("opened", prior["at"]), now)),
                   outcome="recovered" if verified or unaided else "persistent")
        record(root, row, now)
        if accepted and record_outcome(root, row):
            record(root, dict(code=code, outcome="rule_reverted", action=prior["action"]), now)
        group["settled"] = True
        if not symptoms:
            state.get("incidents", {}).pop(category, None)
        del pending[code]
    if (not allowed or pending or fresh(state.get("last_request"), now, 1800)
            or state.get("requests", 0) >= 3):
        return
    adaptive = active_rules(root, now)
    for code in sorted(codes & ACTION.keys()):
        action = ACTION[code]
        if action == "retry_shadow" and (not in_session or "shadow_paused" in codes):
            continue
        if action == "retry_research" and session and (
                session.market_open - timedelta(hours=1) <= now < session.market_close + timedelta(minutes=30)):
            continue
        if age(state["open"][code], now) < (60 if adaptive.get(code) == action else 300):
            continue
        category = tracking.family(code)
        group = state.get("incidents", {}).get(category, {})
        req = dict(code=code, at=start, action=action, instance=pulse.get("instance"),
                   release=pulse.get("release"), id=uuid4().hex, incident=group.get("id"),
                   symptoms=sorted(codes & tracking.GROUPS[category]))
        group["attempted"] = True
        state["last_request"] = start
        state["requests"] = state.get("requests", 0) + 1
        pending[code] = req.copy()
        # Reserve before publication. A crash can waste a slot, never create a fourth.
        save(root / "state.json", state, durable=True)
        record(root, dict(req, outcome="requested"), now)
        save(root / "request.json", req, durable=True)
        break


def module_checksums():
    return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in Path(__file__).parent.glob("*.py") if not p.is_symlink()}


def test_issues(directory, release, now):
    from .release_health import verified
    issues = []
    session = get_trading_session(now.date())
    installed = module_checksums()
    for mode in ("full", "preopen"):
        if mode == "preopen" and (not session or now < session.market_open - timedelta(minutes=30)):
            continue
        result = maybe(directory / (mode + ".json"))
        if (not release or result.get("release") != release or result.get("mode") != mode
                or result.get("passed") is not True or not fresh(result.get("at"), now, 28 * 3600)
                or type(result.get("count")) is not int or result["count"] < (2278 if mode == "full" else 133)):
            issues.append(issue(mode + "_test_gap", "No recent passing isolated test for this release", "critical"))
        elif not installed or result.get("modules") != installed:
            issues.append(issue("release_drift", "Installed modules differ from isolated test files", "critical"))
        elif directory.name == release and not verified(result, directory, Path.cwd()):
            issues.append(issue("environment_drift", "Runtime, release inputs or collected tests differ", "critical"))
        elif mode == "preopen" and datetime.fromisoformat(result["at"]).astimezone(EASTERN).date() != now.date():
            issues.append(issue("preopen_test_gap", "Opening checks did not run today", "critical"))
    return issues


def _guarded_ledger(base):
    doc = maybe(base / "equity_performance.json", 64 * MiB)
    if all(isinstance(doc.get(k), t) for k, t in (("active", dict), ("orders", dict), ("trades", list), ("fills", dict))):
        return doc
    return {}


def check(base, now, checks, release):
    from .independent_audit import audit
    root = base / "maintenance"
    pulse = maybe(root / "pulse.json")
    ledger = _guarded_ledger(base)
    findings = pulse_issues(pulse, now)
    findings.extend(test_issues(checks, release, now))
    if not fresh(object_of(pulse.get("broker")).get("asof"), now, 360):
        findings.append(issue("account_stale", "No synchronized account observation in six minutes"))
    metrics = {"free_mib": shutil.disk_usage(base).free // MiB, "polls": pulse.get("polls"),
               "elapsed_ms": pulse.get("elapsed_ms")}
    from .release_health import capacity
    try:
        metrics["capacity"] = capacity(base, now, metrics)
        if any(v["days_to_threshold"] is not None and v["days_to_threshold"] <= 14
               for v in metrics["capacity"].values()):
            findings.append(issue("capacity_forecast", "Resource threshold projected within two weeks"))
    except (OSError, ValueError, ArithmeticError, TypeError):
        findings.append(issue("capacity_unavailable", "Resource trend unavailable"))
    if metrics["free_mib"] < 4096:
        findings.append(issue("storage_pressure", "Less than 4 GiB free, preserve primary evidence",
                              "critical" if metrics["free_mib"] < 1024 else "warning"))
    if any(not (base / filename).is_file() for filename in LOGS):
        findings.append(issue("logs_missing", "One or more required logs are missing"))
    if not ledger:
        findings.append(issue("ledger_missing", "Paper ledger unreadable", "critical"))
    else:
        try:
            result = audit(ledger, base / "data", now, broker=object_of(pulse.get("broker")), session_days=0)
            findings.extend(result["issues"])
            metrics["audit"] = result["metrics"]
        except Exception as exc:
            findings.append(issue("inspection_failed", "Independent audit failed " + type(exc).__name__, "critical"))
        active = object_of(object_of(ledger.get("execution_refinements")).get("active"))
        if active.get("confirmed") and active.get("probation") is True:
            report = maybe(base / "research/continuity/report.json")
            if (report.get("version") != active.get("version")
                    or not fresh(report.get("checked_at"), now, 7200)
                    or report.get("status") in {"error", "revert", "idle", "inconclusive"}):
                findings.append(issue("continuity_pending", "Confirmed strategy awaiting matched review"))
            metrics["continuity"] = report.get("status", "missing")
    try:
        research, metrics["reports"] = reports(base, now)
        findings.extend(research)
    except Exception as exc:
        findings.append(issue("inspection_failed", "Report audit failed " + type(exc).__name__, "critical"))
    previous = maybe(root / "nightly.json", 8 * MiB)
    if (not fresh(previous.get("at"), now, 28 * 3600) or previous.get("release") != release
            or previous.get("status") != "passed"):
        findings.append(issue("nightly_gap", "Missing or failed overnight checks for installed release", "critical"))
    if previous.get("release") == release:
        findings.extend(previous.get("issues", []))
    return findings, metrics, pulse, ledger


def publish(root, now, state, findings, metrics, release):
    # Limit the public view to counts and fixed identifiers. No account/order IDs, P&L, or raw exceptions.
    codes = sorted({i["code"] for i in findings if i["severity"] != "info"})
    critical = sorted({i["code"] for i in findings if i["severity"] == "critical"})
    doc = dict(at=now.isoformat(), release=release, instance=state.get("progress", {}).get("instance"),
               status="critical" if critical else "warning" if codes else "healthy",
               alerts=codes, critical=critical, issues=findings[:120], standards=STANDARDS, metrics=metrics,
               promotion_checks=not critical and not set(codes).intersection(
                   {*ACTION, "capture_stale", "shadow_paused", "logs_missing", "continuity_pending", "account_stale", "poll_recovery"}))
    save(root / "state.json", state, durable=True)
    save(root / "status.json", doc)
    return doc


def tick(base: Path, now: datetime, checks: Path, release: str) -> dict:
    now = now.astimezone(EASTERN)
    root = base / "maintenance"
    root.mkdir(mode=0o700, exist_ok=True)
    findings, metrics, pulse, ledger = check(base, now, checks, release)
    if not token(pulse.get("instance")) or pulse.get("release") != release:
        findings.append(issue("process_identity", "Trading process and observer release do not match", "critical"))
    state = maybe(root / "state.json")
    if (((root / "state.json").exists() or (root / "request.json").exists())
            and not tracking.valid_state(state, now, ACTION)):
        findings.append(issue("supervisor_state", "Invalid supervisor state, no repair allowed", "critical"))
        # Do not overwrite the only record of cooldowns with an empty state.
        save(root / "status.json", dict(at=now.isoformat(), status="critical", release=release,
             critical=["supervisor_state"], alerts=["supervisor_state"], issues=findings, promotion_checks=False))
        return maybe(root / "status.json")
    day = str(now.date())
    if state.get("day") != day:
        if state.get("day"):
            save(root / "days" / (str(date.fromisoformat(state["day"])) + ".json"), state["counts"])
        state.update(day=day, requests=0, counts={"polls_observed": 0, "fresh_reports": 0,
                                                "critical_samples": 0, "max_cycle_ms": 0})
    if tracking.progress(state, pulse, now):
        findings.append(issue("loop_frozen", "Trading process has stopped advancing completed polls", "critical"))
    codes = {i["code"] for i in findings if i["severity"] != "info"}
    tracking.incidents(state, codes, now, lambda row: record(root, row, now))
    metrics["incidents"] = state["incidents"].copy()
    if not any(i["severity"] == "critical" for i in findings):
        try:
            repair(root, now, codes, state, pulse, ledger, metrics.get("reports"))
        except Exception as error:
            findings.append(issue("repair_unavailable", "Maintenance disabled " + type(error).__name__, "critical"))
    else:
        for prior in state["pending"].values():
            prior["contaminated"] = True
    counts = state["counts"]
    counts["polls_observed"] += 1
    healthy = not codes.intersection({*ACTION, "inspection_failed", "report_mismatch", "replay_version", "lab_epoch"})
    critical = any(i["severity"] == "critical" for i in findings)
    counts["fresh_reports"] += int(healthy)
    counts["critical_samples"] += int(critical)
    tracking.sample(state, now, healthy, critical)
    elapsed = metrics.get("elapsed_ms")
    if type(elapsed) is int and elapsed >= 0:
        counts["max_cycle_ms"] = max(counts["max_cycle_ms"], elapsed)
    save(root / "days" / (day + ".json"), counts)
    return publish(root, now, state, findings, metrics, release)


def nightly(base: Path, now: datetime, release: str, checks: Path):
    from .independent_audit import audit
    from .maintenance_lab import run
    root = base / "maintenance"
    root.mkdir(mode=0o700, exist_ok=True)
    now = now.astimezone(EASTERN)
    session = get_trading_session(now.date())
    if session and session.market_open - timedelta(hours=1) <= now <= session.market_close + timedelta(minutes=30):
        raise RuntimeError("deep assessment deferred for trading")
    ledger = _guarded_ledger(base)
    if not ledger:
        raise RuntimeError("unavailable paper ledger")
    result = audit(ledger, base / "data", now, session_days=3)
    incidents = history(root, now)
    # No updates to the adaptive scheduler when the installation is unverified.
    apply = not test_issues(checks, release, now) and not any(i["severity"] == "critical" for i in result["issues"])
    lab = run(root, now, incidents, apply=apply)
    findings = result["issues"] + lab["issues"]
    if not apply:
        findings.append(issue("maintenance_frozen", "Trial updates deferred pending verification", "info"))
    totals, issues = tracking.coverage(root, now), Counter()
    for event in incidents:
        if event["outcome"] == "detected" and fresh(event["at"], now, 7 * 86400):
            issues[event["code"]] += 1
    observed = totals["observed"]
    freshness = round(100 * totals["fresh"] / totals["expected"], 2) if totals["expected"] else None
    current = [row for row in result["sessions"] if row["current_epoch"]]
    coverage = (round(100 * sum(not row["gaps"] for row in current) / len(current), 2)
                if current else None)
    if current and coverage < STANDARDS["min_complete_capture_pct"]:
        findings.append(issue("recording_completeness", "Recent current-strategy evidence below standard"))
    if any(d["missed_deadlines"] for d in totals["days"]):
        findings.append(issue("missed_deadline", "Observer missed one or more scan, open or exit checks this week"))
    if totals["expected"] >= 60 and freshness < STANDARDS["min_research_fresh_pct"]:
        findings.append(issue("report_reliability", "Weekly report freshness below standard"))
    weekly = dict(at=now.isoformat(), release=release, incidents=dict(issues), samples=observed,
                  research_fresh_pct=freshness, recent_complete_capture_pct=coverage, critical_samples=totals["critical"],
                  inspections=totals, repair_comparison_60d=tracking.comparisons(incidents),
                  verified_recoveries=sum(i["outcome"] == "recovered" and i.get("verified") is True and bool(i.get("action"))
                                          and fresh(i["at"], now, 7*86400) for i in incidents),
                  checker_results=lab["metrics"], evidence=result["metrics"])
    doc = dict(at=now.isoformat(), release=release, status=lab["status"], lab=lab,
               issues=findings[:100], evidence=result)
    save(root / "archive" / f"{now.date()}-{now.strftime('%H%M%S%f')}-{release[:12]}.json", doc)
    save(root / "weekly.json", weekly)
    save(root / "nightly.json", doc)
    return doc


def main():
    import argparse
    import fcntl
    import os
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("nightly", "tick"))
    args = parser.parse_args()
    now = datetime.now(EASTERN)
    base = Path.cwd()
    release = os.environ["TRADEBOT_RELEASE"]
    directory = base / "maintenance"
    if directory.is_symlink():
        raise ValueError("invalid maintenance directory")
    directory.mkdir(mode=0o700, exist_ok=True)
    with (directory / ".lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            if args.mode == "tick":
                return
            fcntl.flock(lock, fcntl.LOCK_EX)
        if not re.fullmatch("[a-f0-9]{40}", release):
            raise ValueError("invalid release")
        checks = Path("/var/lib/tradebot-checks") / release
        result = nightly(base, now, release, checks) if args.mode == "nightly" else tick(base, now, checks, release)
        print("paper inspection", args.mode, result["status"], result.get("alerts", []))
        if result["status"] == "failed":
            raise SystemExit(1)


if __name__ == "__main__":
    main()
