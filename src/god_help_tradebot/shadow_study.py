"""Paper research companion. Never sends orders or modifies logger or promotion state."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
import logging
import os
from pathlib import Path
from time import monotonic, sleep

from . import preopen_history, recent_ticks, tick_history
from .alternative_capture import gap_path, impaired, report as alternative_report
from .excursions import paper_history
from .float_evidence import fingerprint as share_fingerprint
from .history_backfill import off_hours
from .research import read_json, write_json
from .schedule import EASTERN, get_trading_session, replay_calendar
from .shadow_replay import delay_study, metrics, profiles, replay, requests
from .shadow_sim import RULES, candidate_inputs, simulate


def _signature(paths, config):
    digest = sha256((RULES + "/decision-paths-v4/" + str(config)).encode())
    for path in paths:
        if path.exists():
            stat = path.stat()
            digest.update(f"{path.parent.name}/{path.name}/{stat.st_size}/{stat.st_mtime_ns}".encode())
    return digest.hexdigest()


def live(root: Path, data: Path, now: datetime):
    """Rebuild from the append-only tape, including restarts and any missing samples."""
    day = now.astimezone(EASTERN).date()
    result = replay(data, day, now)
    result.update(asof=now.isoformat(), rules=RULES, observed=metrics(result["rows"]),
                  delayed_summary=metrics(result["delayed"]))
    write_json(root / "shadow" / "current.json", result, compact=True)
    return result


def _history(root, data, now, deadline, contexts=None):
    recorded, delayed, missing = [], [], []
    completed = 0
    today = now.astimezone(EASTERN).date()
    for name in sorted({p.stem for base in (data, data / "shadow") for p in base.glob("????-??-??.jsonl")},
                       reverse=True):
        day = date.fromisoformat(name)
        session = get_trading_session(day)
        if not session or now < session.market_close + timedelta(minutes=20) or (today-day).days > 365:
            continue
        target = root / "shadow" / "days" / (name + ".json")
        paths = [base / (name + ".jsonl") for base in (data, data/"shadow", data/"shadow"/"delayed")]
        paths.append(gap_path(data, day))
        def signature():
            try:
                shares = share_fingerprint(data / "fundamentals" / (name + ".jsonl"))
            except (OSError, ValueError):
                # Optional short-interest data cannot veto ordinary quote replays.
                shares = "unavailable"
            return _signature(paths, (session, shares))

        try:
            key = signature()
            info = read_json(target, {})
            if info.get("signature") != key:
                if monotonic() >= deadline:
                    missing.append(name)
                    continue
                info = replay(data, day, now)
                if signature() != key:
                    missing.append(name)
                    continue
                info["signature"] = key
                write_json(target, info, compact=True)
            if contexts is not None:
                contexts[name] = info.get("decision_context", {})
            completed += 1
            recorded.extend(info["rows"])
            delayed.extend(info["delayed"])
        except (OSError, ValueError, KeyError, AttributeError, TypeError, OverflowError):
            missing.append(name)
    return completed, missing, recorded, delayed


def _tapes(root, rows, asof, deadline):
    by_pair = defaultdict(list)
    for row in rows:
        by_pair[row["time"][:10], row["symbol"]].append(row)
    results, status = [], Counter()
    for (day, symbol), batch in by_pair.items():
        key = date.fromisoformat(day)
        report = tick_history.inventory(root / "ticks", key, symbol)
        if report["status"] != "complete":
            status[report["status"]] += 1
            continue
        # Recheck the source checksum on every fresh replay. A changed set of
        # candidate inputs or a replaced tape invalidates any earlier result.
        inputs = [candidate_inputs(row) for row in batch]
        cache = root / "shadow" / "tapes" / day / (sha256(symbol.encode()).hexdigest()[:20] + ".json")
        signature = sha256(json.dumps([RULES, "excursions-v1", inputs, report], sort_keys=True).encode()).hexdigest()
        try:
            previous = read_json(cache, {})
            if previous.get("signature") != signature or not report.get("digest"):
                if monotonic() >= deadline:
                    status["pending"] += 1
                    continue
                events = tick_history.events(root / "ticks", key, symbol)
                # Keep archived decisions and independently reconstructed premarket
                # candidates in separate runs even when the same ticker appears twice.
                groups = defaultdict(list)
                for row in inputs:
                    groups[row["cohort"]].append(row)
                outcome = []
                for i, group in enumerate(groups.values()):
                    if i:
                        events = tick_history.events(root / "ticks", key, symbol)
                    outcome += simulate(group, events, asof, source=report["source"])
                previous = dict(signature=signature, rows=outcome, promotion_eligible=False)
                write_json(cache, previous, compact=True)
            results.extend(previous["rows"])
            status["complete"] += 1
        except (ValueError, OSError, TypeError, KeyError):
            status["invalid"] += 1
    return dict(status), results


@replay_calendar()
def refresh(root: Path, data: Path, now: datetime, *, seconds: float = 90):
    """Cache completed sessions and publish distinct strata without pooling overlapping days."""
    deadline = monotonic() + seconds
    contexts = {}
    count, gaps, recorded, delayed = _history(root, data, now, deadline, contexts)
    bad = {day for day in contexts if impaired(data, day)}
    clean = [r for r in recorded if r["time"][:10] not in bad]
    study = preopen_history.build(root / "webull", seconds=max(0, deadline - monotonic()))
    comparison = []
    for row in study["rows"]:
        stamp = datetime.fromisoformat(row["time"])
        session = get_trading_session(stamp.date())
        if session and session.market_close + timedelta(minutes=20) <= now:
            comparison.append({**row, "cohort": "preopen_m5"})
    candidates = clean + comparison
    plan = requests(candidates)
    directory = root / "shadow"
    if not gaps and study["status"] == "measured":
        write_json(directory / "requests.json", dict(rules=RULES, promotion_eligible=False, pairs=plan), compact=True)
    status, tapes = _tapes(root, candidates, now, deadline)
    write_json(directory / "reconstructed.json", dict(rows=tapes, promotion_eligible=False), compact=True)
    sources = {r["source"] for r in tapes}
    by_source = {src: {k: metrics(r for r in tapes if r["source"] == src and r["cohort"] == k)
                       for k in ("forward", "archived_scan", "preopen_m5")} for src in sorted(sources)}
    payload = dict(rules=RULES, promotion_eligible=False, generated_at=now.isoformat(),
                   status="processing" if gaps or study["status"] != "measured" or status.get("pending") else "audited",
                   recorded_days=count, pending_days=gaps, forward=metrics(r for r in recorded if r["cohort"] == "forward"),
                   forward_main=metrics(r for r in recorded if r.get("main")),
                   forward_by_quarter=profiles([r for r in recorded if r["cohort"] == "forward"]),
                   archived_scans=metrics(r for r in recorded if r["cohort"] == "archived_scan"),
                   delayed=metrics(delayed), reconstructions=by_source, recent_ticks=recent_ticks.summary(root),
                   preopen=dict(status=study["status"], symbols_processed=study["covered"],
                                by_side=dict(Counter(r["side"] for r in comparison)),
                                days=len({r["time"][:10] for r in comparison})),
                   historical_pairs=len(plan), historical_sessions=len({p["day"] for p in plan}),
                   tape_status=status, collection=read_json(directory / "collection.json", {}).get("status", "not_run"),
                   method="Independent single-share simulations, 2 bps adverse slippage and $0.005 per share per leg. "
                          "Sampled books can miss touches. Gaps, overflow and unknown borrow are reported. "
                          "Sessions and symbols overlap across comparisons. No contribution to logger batches.")
    # Separate research budgets. Neither simulated path contributes fills to the promotion ledger.
    from . import fallback_study, main_research
    from . import capture_audit
    payload["capture_archive"] = capture_audit.archive(data, now, deadline=min(deadline, monotonic()+5))
    try:
        from . import history_recovery
        payload["history_recovery"] = history_recovery.refresh(
            root / "webull", data, now, deadline=min(deadline, monotonic()+10))
    except Exception as error:
        # An unavailable historical provider must not stall prospective journals.
        payload["history_recovery"] = dict(status="invalid", error=type(error).__name__, promotion_eligible=False)
    if study["status"] == "measured":
        payload["main_research"] = main_research.build(root / "webull", seconds=min(30, max(0, deadline - monotonic())))
    else:
        payload["main_research"] = {"status": "waiting_for_history", "promotion_eligible": False}
    payload["paper_paths"], campaigns = paper_history(data, now)
    from . import bracket_research
    try:
        payload["bracket_research"] = bracket_research.shadow(
            root, data, now, campaigns, deadline=min(deadline, monotonic()+10))
    except Exception as error:
        payload["bracket_research"] = dict(status="invalid", error=type(error).__name__, promotion_eligible=False)
    payload["fallback_research"] = fallback_study.build(
        root, data, now, seconds=min(30, max(0, deadline - monotonic())), campaigns=campaigns)
    from .borrow_evidence import report as short_report
    from .observed_specialists import observed_specialists
    payload["short_evidence"] = short_report(root, data, now, clean)
    payload["entry_delays"] = {group: delay_study([r for r in clean if r["cohort"] == group])
                               for group in ("forward", "archived_scan")}
    payload["observed_specialists"] = observed_specialists(root, count - len(bad), clean, data,
                                                         seconds=min(10, max(0, deadline - monotonic())))
    from . import locked_validation, opportunity
    payload["alternative_coverage"] = alternative_report(root, data, now, seconds=min(10, max(0, deadline-monotonic())))
    bad.update(payload["alternative_coverage"]["impaired_days"])
    opening = payload["main_research"].get("opening_comparison", {})
    payload["opportunity_attribution"] = opportunity.report(recorded, contexts, campaigns, opening, bad)
    if gaps or payload["main_research"]["status"] != "measured":
        payload["locked_validation"] = dict(status="waiting_for_inputs", promotion_eligible=False)
    else:
        payload["locked_validation"] = locked_validation.audit(root, opening, now, recorded, bad)
    fallback = payload["fallback_research"]
    history = payload["main_research"].pop("fallback_history", {})
    forward = fallback.pop("forward_rows", [])
    if (not gaps and payload["main_research"]["status"] == "measured" and not fallback.get("pending_days")
            and not fallback.get("invalid_days") and fallback.get("status") != "processing"):
        fallback["locked_validation"] = locked_validation.audit(
            root, history, now, forward, bad.union(fallback.get("impaired_days", [])), tier="fallback")
    else:
        fallback["locked_validation"] = dict(status="waiting_for_inputs", promotion_eligible=False)
    # Keep research-only slates out of both the legacy locks and execution evidence.
    from . import finalists, forward_finalists
    main = payload["main_research"]
    invalid = {day for day, ctx in contexts.items() if ctx.get("forward_finalists", {}).get("status") == "invalid"}
    main["forward_discovery"] = forward_finalists.discovery(contexts, bad)
    observed = [r for context in contexts.values() for r in
                context.get("forward_finalists", {}).get("finalists", [])]
    pending = set()
    if gaps:
        pending.add("main")
    if fallback.get("pending_days") or fallback.get("invalid_days") or fallback.get("status") == "processing":
        pending.add("fallback")
    payload["finalist_research"] = finalists.audit(
        root, now, {"main": main.pop("main_finalists", []), "fallback": history.pop("finalists", [])},
        {"main": observed, "fallback": fallback.pop("finalists", [])},
        {"main": bad.union(invalid), "fallback": bad.union(fallback.get("impaired_days", []))}, pending,
        schedules={"main": opening.get("session_days"), "fallback": history.get("session_days")})
    from . import ranking_fit
    payload["ranking_inputs"] = ranking_fit.capture(root, data, payload["finalist_research"])
    from . import signal_fit
    payload["signal_learning"] = signal_fit.capture(root, data, payload["finalist_research"], deadline=deadline)
    from . import shadow_diagnostics
    payload["selection_diagnostics"] = shadow_diagnostics.review(
        root, data, now, recorded, campaigns,
        bad.union(invalid, fallback.get("impaired_days", []), payload["paper_paths"].get("invalid", [])),
        pending, payload["finalist_research"], min(deadline, monotonic() + 10))
    from . import learning_audit
    try:
        payload["adaptive_learning"] = learning_audit.refresh(root, data, payload, now, campaigns, deadline)
    except Exception as error:
        payload["adaptive_learning"] = dict(status="invalid", promotion_eligible=False,
                                            error=type(error).__name__, tiers={})
    finally:
        payload["main_research"].pop("_adaptive_scans", None)
    fallback["historical"] = ({k: v for k, v in history.items() if k != "forward_rows"} or
                              dict(status="waiting_for_history", promotion_eligible=False))
    # Preserve full inputs in the audit journal, keep both public reports compact.
    if opening:
        payload["main_research"]["opening_comparison"] = {
            k: v for k, v in opening.items() if k != "forward_rows"
        }
    payload["fingerprint"] = sha256(json.dumps({k: v for k, v in payload.items() if k != "generated_at"},
                                                sort_keys=True).encode()).hexdigest()
    write_json(directory / "summary.json", payload)
    return payload


def summary(root):
    try:
        report = read_json(root / "shadow" / "summary.json", {})
        if report and report.get("rules") == RULES and report.get("promotion_eligible") is False:
            return report
        return {}
    except (ValueError, OSError, AttributeError):
        return {"status": "invalid", "promotion_eligible": False}


def _recent(root, data, now, deadline):
    """One off-hours page per watched symbol. No trade client or account identifiers."""
    from .broker import WEBULL_REGION, WEBULL_SANDBOX_ENDPOINT
    day = now.date()
    session = get_trading_session(day)
    if not session or now < session.market_close + timedelta(minutes=30):
        return
    path = root / "shadow" / "recent.json"
    progress = read_json(path, {})
    if progress.get("day") != day.isoformat():
        progress = {"day": day.isoformat(), "symbols": {}, "promotion_eligible": False}
    if not all(os.environ.get(k) for k in ("WEBULL_API_KEY", "WEBULL_API_SECRET")):
        return
    from webull.core.client import ApiClient
    from webull.data.data_client import DataClient
    from .shadow_replay import _rows
    names = dict.fromkeys(row["symbol"] for _, row in _rows(data / "shadow" / f"{day}.jsonl", sidecar=True)
                          if "snapshot" in row and row.get("watched"))
    api = ApiClient(os.environ["WEBULL_API_KEY"], os.environ["WEBULL_API_SECRET"], WEBULL_REGION)
    api.add_endpoint(WEBULL_REGION, WEBULL_SANDBOX_ENDPOINT)
    get_tick = DataClient(api).market_data.get_tick
    for symbol in list(names)[:20]:
        if monotonic() >= deadline:
            break
        if progress["symbols"].get(symbol) in ("recorded", "unchanged", "empty"):
            continue
        result = recent_ticks.collect(root, symbol, get_tick, datetime.now(EASTERN))
        progress["symbols"][symbol] = result["status"]
        write_json(path, progress)
        if result["status"] in ("permission_blocked", "rate_limited", "storage_blocked"):
            break
        sleep(3.1)


def download(root: Path, data: Path, now: datetime, *, seconds=120, max_requests=60):
    """Read-only, bounded acquisition in a separate off-hours process."""
    if not off_hours(now) or (root / "shadow" / "pause").exists():
        return
    deadline = monotonic() + seconds
    _recent(root, data, now, deadline)
    queue = read_json(root / "shadow" / "requests.json", {})
    state = {"status": "missing_credentials", "requests": 0, "promotion_eligible": False, "at": now.isoformat()}
    if tick_history.available() and queue.get("rules") == RULES and queue.get("promotion_eligible") is False:
        state["status"] = "idle"
        # Rotating avoids starving later days behind a very busy or rejected symbol.
        pairs = queue["pairs"]
        last = read_json(root / "shadow" / "collection.json", {}).get("last")
        start = pairs.index(last) + 1 if last in pairs else 0
        for item in pairs[start:] + pairs[:start]:
            if (monotonic() >= deadline or state["requests"] >= max_requests
                    or not off_hours(datetime.now(EASTERN)) or (root / "shadow" / "pause").exists()):
                break
            report = tick_history.collect(root / "ticks", date.fromisoformat(item["day"]), item["symbol"],
                                          max_requests=min(5, max_requests - state["requests"]))
            state["requests"] += report["requests"]
            state["status"] = report["status"]
            state["last"] = item
            if report["status"] not in ("partial", "complete", "empty", "invalid", "not_ready"):
                break
    write_json(root / "shadow" / "collection.json", state)
    return state


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("research"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--mode", choices=("audit", "live", "download", "import"), default="audit")
    parser.add_argument("--day", type=date.fromisoformat)
    parser.add_argument("--symbol")
    parser.add_argument("--quotes", type=Path)
    parser.add_argument("--trades", type=Path)
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    if hasattr(os, "nice"):
        os.nice(14)
    now = datetime.now(EASTERN)
    if args.mode == "import":
        if not all((args.day, args.symbol, args.quotes, args.trades)):
            parser.error("import requires --day, --symbol, --quotes and --trades")
        result = tick_history.import_files(args.root / "ticks", args.day, args.symbol, args.quotes, args.trades)
    elif args.mode == "live":
        result = live(args.root, args.data, now)
        from .repair_evidence import worker_done
        worker_done(args.root, "retry_shadow", result)
    elif args.mode == "download":
        result = download(args.root, args.data, now)
    else:
        result = refresh(args.root, args.data, now, seconds=360)
    print((result or {}).get("status", "done"))


if __name__ == "__main__":
    main()
