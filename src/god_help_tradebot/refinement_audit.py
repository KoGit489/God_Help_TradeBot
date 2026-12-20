"""Post-confirmation comparisons of the *one* displaced configuration against its successor.

The paper controller owns the plan and the ledger. The credential-free worker seals
disjoint windows after confirmation, including missing sessions. Only the controller
may undo a refinement, after checking the sealed results and actual paper fills.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
import logging
from math import comb, fsum, isclose
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from . import ranking_evidence, ranking_policy
from .config import STRATEGY_EPOCH
from .decision_trace import reliable
from .logger_evidence import net_pnl
from .research import (POLICY, _BudgetExceeded, _config_from, acceptable, compatible_parameters,
                       fixed_fingerprint, read_json, research_parameters, write_json)
from .schedule import EASTERN, get_trading_session

RULES = "confirmed-paper-comparison-v1"
HALF = 20
HORIZON = 2 * HALF
LOG = logging.getLogger("god_help_tradebot")
INVALID = (ValueError, KeyError, AttributeError, TypeError, ArithmeticError, IndexError)


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def _plan(active):
    anchor = active["monitor"]
    return {**{k: active[k] for k in ("parameters", "previous", "version", "fixed_fingerprint")},
            "rules": RULES, "sessions": HORIZON, "start": anchor["start"], "sequence": anchor["sequence"],
            "offset": anchor["offset"], "predecessor": _digest(active.get("prior_active"))}


def _check_plan(plan, config):
    if (not config.paper_mode or not config.timed_trailing_mode
            or plan.get("rules") != RULES or plan["sessions"] != HORIZON
            or plan["fixed_fingerprint"] != fixed_fingerprint(config)
            or not compatible_parameters(config, plan["parameters"])
            or not compatible_parameters(config, plan["previous"])
            or plan["previous"] == plan["parameters"] or plan["parameters"] != research_parameters(config)
            or type(plan["sequence"]) is not int or plan["sequence"] <= 0
            or type(plan["offset"]) is not int or plan["offset"] < 0):
        raise ValueError("monitoring plan disagrees with the active paper configuration")
    return ranking_policy.change(plan["parameters"], plan["previous"])


def plan_for(ledger, config, now):
    """Anchor legacy confirmations on first observation, never on their earlier best date."""
    changes = ledger.data["execution_refinements"]
    active = changes["active"]
    if not (active and active.get("confirmed") is True and active.get("probation") is True
            and config.timed_trailing_mode and config.paper_mode):
        return None
    for event in reversed(changes["history"]):
        if event["action"] == "promotion" and event["version"] == active["version"]:
            if any(event[k] != active[k] for k in ("previous", "parameters")):
                raise ValueError("refinement no longer matches its original promotion")
            break
    if "monitor" not in active:
        active["monitor"] = dict(start=now.astimezone(EASTERN).date().isoformat(),
                                 sequence=max(1, len(changes["history"])), offset=len(ledger.data["trades"]))
        try:
            plan = _plan(active)
            _check_plan(plan, config)
            active["monitor"]["identity"] = _digest(plan)
            ledger.save()
        except Exception:
            active.pop("monitor")
            raise
    plan = _plan(active)
    if _digest(plan) != active["monitor"]["identity"]:
        raise ValueError("changed confirmation anchor")
    _check_plan(plan, config)
    return plan


def _completed(plan, now):
    day = date.fromisoformat(plan["start"]) + timedelta(days=1)
    today = now.astimezone(EASTERN).date()
    # Never select a block by availability of returns or quote files.
    days = []
    while day < today:
        if get_trading_session(day):
            days.append(day.isoformat())
        day += timedelta(days=1)
    return days


def _seal(path: Path, data):
    """Atomic create-only publication. An interrupted run cannot replace or truncate a block."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError("unexpected link in audit directory")
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temp = Path(file.name)
    try:
        temp.write_text(json.dumps(dict(data, digest=_digest(data)), allow_nan=False), encoding="utf-8")
        if os.name == "nt":
            os.rename(temp, path)  # Windows rename never overwrites.
        else:
            os.link(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_period(folder, identity, index, expected):
    path = folder / identity[:20] / f"{index:06}.json"
    if path.parent.is_symlink() or path.is_symlink() or path.stat().st_size > 4_000_000:
        raise ValueError("invalid period file")
    record = read_json(path)
    seal = record.pop("digest")
    if (record["identity"] != identity or record["index"] != index
            or record["days"] != expected or _digest(record) != seal):
        raise ValueError("changed comparison window")
    return record


def _validated(part, plan, tier):
    """Require genuine replay coverage for every scheduled date in both arms."""
    for label in ("baseline", "candidate"):
        result = part[label]
        indexed = ranking_evidence._rows(result)
        if (list(indexed) != part["days"] or set(result["by_day"]) != set(indexed)
                or result["logger_evidence"]["missing_boards"]
                or result.get("missed_exit_windows") or result["on_time_exit_rate"] != 1
                or not reliable(result, baseline=label == "baseline")
                or not isclose(fsum(r["net_pnl"] for r in indexed.values()), result["net_pnl"], abs_tol=.01)
                or any(result.get(k) for k in ("errors", "missing_signals", "entry_quote_gaps", "exit_quote_gaps",
                                               "truncated_exit_replay", "open_exposure", "borrow_gaps",
                                               "review_seed_gaps", "peak_input_gaps", "truncated_peak_replay"))):
            raise ValueError("incomplete replay")
    if not ranking_policy.traced(tier, plan["parameters"], plan["previous"], part, required=bool(tier)):
        raise ValueError("unmatched ranking identities")


def _pairs(part, tier):
    for a, b in zip(part["baseline"]["logger_evidence"]["rows"], part["candidate"]["logger_evidence"]["rows"]):
        if tier and (a["main"] != (tier == "main") or b["main"] != a["main"]):
            continue
        yield a, b


def _metrics(parts):
    # Report the four cohorts even when there isn't enough evidence to act.
    report = {}
    for label in ("baseline", "candidate"):
        rows = [r for p in parts for r in p[label]["logger_evidence"]["rows"]]
        report[label] = {}
        for group in ("main", "fallback"):
            for side in ("long", "short"):
                subset = [r for r in rows if r["main"] == (group == "main") and r["direction"] == side]
                report[label][f"{group}_{side}"] = dict(samples=len(subset),
                                                        targets=sum(map(ranking_evidence._hit, subset)),
                                                        net=fsum(r["net_pnl"] for r in subset))
    return report


def _assessment(parts, plan, tier, trial):
    """Require sustained, material deterioration. One look per disjoint, predeclared trial."""
    from .recorded_research import directional_evidence, fallback_evidence, significance

    stats = _metrics(parts)
    if len(parts) != 2:
        return dict(status="collecting", cohorts=stats)
    names = Counter()
    losses = 0
    changes = []
    sustained = True
    for part in parts:
        gained = losses_before = 0
        for a, b in _pairs(part, tier):
            if tier and (a["symbol"], a["direction"]) == (b["symbol"], b["direction"]):
                continue
            changes.append(b["net_pnl"] - a["net_pnl"])
            if ranking_evidence._hit(b) and not ranking_evidence._hit(a):
                gained += 1
                names[b["symbol"]] += 1
            if ranking_evidence._hit(a) and not ranking_evidence._hit(b):
                losses_before += 1
        losses += losses_before
        sustained &= (gained > losses_before and fsum(a["net_pnl"] for a, _ in _pairs(part, tier)) < 0
                      and acceptable(part["baseline"], part["candidate"], HALF, logger_targets=True))
    gains = sum(names.values())
    n = gains + losses
    tail = sum(comb(n, i) for i in range(gains, n + 1)) / 2**n
    # Spend at most .05 over the full challenger family, successive promotions
    # and every future look. Gaps consume their look, never move a window.
    seq = plan["sequence"]
    alpha = .05 / (ranking_evidence.FAMILY * seq * (seq + 1) * trial * (trial + 1))
    main, fallback = directional_evidence(parts), fallback_evidence(parts)
    if not main["sufficient"] or not fallback["sufficient"]:
        return dict(status="incomplete_evidence", reason="insufficient directional coverage", cohorts=stats)
    checks = dict(sustained=sustained, main=main["passed"], fallback=fallback["passed"],
                  effect=significance(_digest(plan), parts)["passed"], paired_hits=tail <= alpha,
                  diversity=len(names) >= 5 and max(names.values()) * 5 <= gains,
                  robust=bool(changes) and fsum(changes) > max(0, max(changes)))
    declining = all(fsum(a["net_pnl"] for a, _ in _pairs(part, tier)) < 0 for part in parts)
    return dict(status="revert" if all(checks.values()) else "inconclusive" if declining else "healthy", checks=checks,
                cohorts=stats, gains=gains, losses=losses, tail=tail, alpha=alpha)


def _sources(store, days):
    from .recorded_history import _stream_signature
    sources = {}
    for row in store.days():
        day = row["day"]
        if day not in days:
            continue
        raw = store.live_data / f"{day}.jsonl"
        if raw.is_symlink() or not raw.is_file():
            continue
        stat = raw.stat()
        if (stat.st_mtime_ns == row["raw_mtime_ns"] and stat.st_size == row["raw_size"]
                and _stream_signature(raw) == row.get("stream_signature")):
            sources[day] = [row["hash"], row["fingerprint"], row["compact_version"]]
    return sources


def _compute(pipeline, config, plan, now, *, through=None):
    folder = pipeline.root / "continuity"
    identity = _digest(plan)
    tier = _check_plan(plan, config)
    days = _completed(plan, now)[:through]
    trial = 1 + (max(1, len(days)) - 1) // HORIZON
    dates = days[(trial-1)*HORIZON:]
    result = dict(identity=identity, trial=trial, sessions=len(dates), required=HORIZON,
                  version=plan["version"], ranking_tier=tier, status="collecting")
    if trial > 1:
        # Never reuse even one day from an earlier look after a retrospective
        # calendar change. Check the adjacent already-sealed boundary.
        last_index = 2 * (trial - 1)
        previous = folder / identity[:20] / f"{last_index:06}.json"
        if previous.exists():
            end = (trial - 1) * HORIZON
            _read_period(folder, identity, last_index, days[end-HALF:end])
    records = []
    for i in range(len(dates) // HALF):
        index = (trial - 1) * 2 + i + 1
        scheduled = dates[i*HALF:(i+1)*HALF]
        sources = _sources(pipeline.store, scheduled)
        path = folder / identity[:20] / f"{index:06}.json"
        if not path.exists():
            part = dict(identity=identity, index=index, days=scheduled, sources=sources)
            if list(sources) == scheduled:
                part["baseline"] = pipeline.replay_window(scheduled, config)
                part["candidate"] = pipeline.replay_window(scheduled, replace(config, **plan["previous"]))
            _seal(path, part)
        frozen = _read_period(folder, identity, index, scheduled)
        if list(sources) != scheduled or frozen["sources"] != sources:
            return dict(result, status="incomplete_evidence", reason="missing or revised session")
        try:
            _validated(frozen, plan, tier)
        except INVALID:
            return dict(result, status="incomplete_evidence", reason="unverified paired decisions or fills")
        records.append(frozen)
    if records:
        result.update(_assessment(records, plan, tier, trial))
        result["evidence"] = _digest(records)
    return result


def _scheduled(pipeline, config, plan, now):
    """Retain each scheduled look. Never move a window, choose by results, or issue a stale action."""
    folder = pipeline.root / "continuity" / _digest(plan)[:20]
    total = len(_completed(plan, now))
    closed = total // HORIZON
    overdue = next((i for i in range(1, closed + 1)
                    if not (folder / f"review-{i:06}.json").exists()), None)
    caught = None
    if overdue and overdue * HORIZON < total:
        # One backlog block per hourly pass. Prior sealed missing evidence stays missing.
        caught = _compute(pipeline, config, plan, now, through=overdue * HORIZON)
        _seal(folder / f"review-{overdue:06}.json", dict(caught, late=True, actionable=False))
    result = _compute(pipeline, config, plan, now)
    path = folder / f"review-{closed:06}.json"
    if closed and total % HORIZON == 0 and not path.exists():
        _seal(path, dict(result, late=False))
    if caught is not None:
        result["late_review"] = dict(trial=overdue, status=caught["status"], actionable=False)
    return result


def audit(pipeline, now, *, pending=False, budget_error=_BudgetExceeded):
    """Called only inside the hourly worker lock, after compaction. No access to broker state."""
    folder = pipeline.root / "continuity"
    if not (folder / "plan.json").is_file():
        return
    plan = None
    try:
        plan = read_json(folder / "plan.json")
        if plan is None:
            result = {"status": "idle"}
        elif pending:
            result = {"status": "collecting", "reason": "compaction pending"}
        else:
            if read_json(pipeline.root / "policy.json") != POLICY:
                raise ValueError("unapproved research rules")
            config = _config_from(read_json(pipeline.root / "active-baseline.json"))
            if pipeline.store.today != now.astimezone(EASTERN).date():
                raise ValueError("no fresh compaction")
            result = _scheduled(pipeline, config, plan, now)
    except budget_error:
        result = {"status": "collecting", "reason": "replay budget exhausted"}
    except Exception as exc:
        LOG.warning("[continuity_gap] %s", type(exc).__name__)
        result = {"status": "error", "reason": type(exc).__name__}
    if isinstance(plan, dict) and isinstance(plan.get("version"), str):
        result.setdefault("version", plan["version"])
    write_json(folder / "report.json", dict(result, checked_at=now.isoformat(), promotion_eligible=False))


def _losses(parts, trades, tier):
    """Actual account fills must match the active decisions and independently confirm losses."""
    from .topmovers import trade_day
    days = [day for part in parts for day in part["days"]]
    actual = [trade for trade in trades if trade_day(trade).isoformat() >= days[0]]
    if [trade_day(t).isoformat() for t in actual] != days:
        return False
    for i, part in enumerate(parts):
        pnl = Decimal(0)
        for row, trade in zip(part["baseline"]["logger_evidence"]["rows"], actual[i*HALF:]):
            opened, closed = Decimal(trade["entry_notional"]), Decimal(trade["exit_notional"])
            gross = (closed - opened) * (-1 if trade["direction"] == "short" else 1)
            settled = datetime.fromisoformat(trade["closed_at"])
            if (trade.get("strategy") != STRATEGY_EPOCH or trade.get("promotion_eligible", True) is not True
                    or settled.tzinfo is None or settled.astimezone(EASTERN).date().isoformat() != row["day"]
                    or not (opened > 0 and closed > 0)
                    or gross.quantize(Decimal(".01")) != Decimal(trade["realized_pnl_usd"])
                    or (trade["symbol"], trade["direction"], not trade.get("fallback")) !=
                    (row["symbol"], row["direction"], row["main"])
                    or trade["entry_quantity"] != trade["exit_quantity"] or trade["entry_quantity"] <= 0):
                return False
            if tier is None or (tier == "main") == row["main"]:
                pnl += net_pnl(trade)
        if pnl >= 0:
            return False
    return True


def _evidence(folder, plan, report, loop, now):
    """Recalculate every decision from immutable evidence instead of trusting a worker action flag."""
    identity = _digest(plan)
    checked = datetime.fromisoformat(report["checked_at"])
    if (report["identity"] != identity or report["version"] != plan["version"]
            or checked.tzinfo is None or not timedelta(0) <= now - checked <= timedelta(hours=2)
            or checked.astimezone(EASTERN).date() != now.astimezone(EASTERN).date()):
        return False
    days = _completed(plan, now)
    trial, remainder = divmod(len(days), HORIZON)
    if remainder or trial <= 0 or trial != report["trial"]:
        return False
    tier = ranking_policy.change(plan["parameters"], plan["previous"])
    parts = []
    for i in range(2):
        dates = days[-HORIZON:][i*HALF:(i+1)*HALF]
        part = _read_period(folder, identity, 2*trial-1+i, dates)
        if sorted(part["sources"]) != dates:
            return False
        _validated(part, plan, tier)
        parts.append(part)
    if _digest(parts) != report["evidence"]:
        return False
    from .recorded_history import RecordedStore
    directory = getattr(getattr(loop, "recorder", None), "data_dir", None)
    if not directory:
        return False
    store = RecordedStore(folder.parent, directory)
    if _sources(store, days[-HORIZON:]) != {k: v for part in parts for k, v in part["sources"].items()}:
        return False
    expected = _assessment(parts, plan, tier, trial)
    return (expected["status"] == "revert" and all(expected[k] == report[k] for k in expected)
            and _losses(parts, loop.performance_store.data["trades"][plan["offset"]:], tier))


def _idle(loop, now):
    session = get_trading_session(now.date())
    # Only restore between sessions. The account must also be independently reconciled.
    if session and session.market_open - timedelta(minutes=30) <= now < session.market_close:
        return False
    return (not getattr(loop.broker, "live_mode", False) and not getattr(loop, "protection_urgent", False)
            and not any(getattr(loop, key, None) for key in (
                "_account_recovery_required", "_pending_entry", "_pending_limit", "_pending_exits",
                "_opening_pick", "_filled_exits_pending_reconcile", "_cancel_requested", "exit_plans"))
            and not any(loop.performance_store.data.get(key) for key in (
                "paused", "submission_uncertain", "active", "orders", "allocation")))


def _flat(broker):
    from .paper import OrderStatus, PaperBroker
    if any(pos.quantity for pos in broker.get_positions().values()):
        return False
    if hasattr(broker, "assert_no_remote_open_orders"):
        if not getattr(broker, "sandbox_mode", False) or broker.open_orders():
            return False
        broker.assert_no_remote_open_orders()
        return True
    return isinstance(broker, PaperBroker) and not any(
        order.status is OrderStatus.OPEN for order in broker.orders.values())


def review(root, loop, summary):
    """Only restore ledger-owned values. No worker-supplied setting ever reaches the trading loop."""
    from .monitor import LoopEvent
    from .research import _confirmed_predecessor

    folder = root / "continuity"
    now = loop._now().astimezone(EASTERN)
    ledger = loop.performance_store
    if getattr(loop.broker, "live_mode", False):
        return False
    plan = plan_for(ledger, loop._base_config, now)
    path = folder / "plan.json"
    if folder.is_symlink() or path.is_symlink():
        raise ValueError("unexpected link in continuity plan")
    try:
        changed = read_json(path) != plan
    except ValueError:
        # The ledger owns the configuration. A torn copy is safe to rebuild.
        changed = True
    if changed:
        write_json(path, plan)
    if not plan or not _idle(loop, now):
        return False
    report = read_json(folder / "report.json") or {}
    if (report.get("status") != "revert" or read_json(root / "policy.json") != POLICY
            or not _evidence(folder, plan, report, loop, now)):
        return False
    changes = ledger.data["execution_refinements"]
    active = changes["active"]
    prior = _confirmed_predecessor(active, changes)
    if active.get("prior_active") and prior is None:
        return False
    if prior and (prior["version"] in changes["rejected"] or not prior.get("confirmed")
                  or prior["fixed_fingerprint"] != plan["fixed_fingerprint"]):
        return False
    restored = replace(loop._base_config, **active["previous"])
    effective = ledger.effective_config(restored)
    if not _flat(loop.broker) or not _idle(loop, loop._now().astimezone(EASTERN)):
        return False
    event = dict(action="rollback", version=active["version"], at=now.isoformat(),
                 reason="confirmed_deterioration", evidence=report["evidence"],
                 plan=report["identity"], trial=report["trial"])
    if active.get("ranking_tier"):
        event["ranking_tier"] = active["ranking_tier"]
    ledger.data["execution_refinements"] = dict(changes, active=prior, history=changes["history"] + [event],
                                               rejected=changes["rejected"] + [active["version"]])
    try:
        ledger.save()
    except Exception:
        ledger.data["execution_refinements"] = changes
        raise
    loop._base_config, loop.config = restored, effective
    summary.events.append(LoopEvent("research_rollback", "account",
                                    "confirmed refinement reverted after sustained paired deterioration"))
    write_json(root / "rollback.json", event)
    write_json(path, None)
    return True
