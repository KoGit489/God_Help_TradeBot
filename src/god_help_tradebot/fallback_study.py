"""Forward-only, one-share fallback comparisons for the two research reports.

No account, submission, selection, promotion or logger state is read or changed.
Only the independently captured fallback tape supplies picks and market events.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import json
from pathlib import Path
from time import monotonic

from .execution_evidence import entry_report_known, fresh, source_time
from .exits import BRACKET_RULES
from .fallback import FALLBACK_RULES, shadow_slots
from .research import read_json, write_json
from .schedule import EASTERN, get_trading_session, replay_calendar
from .shadow_replay import metrics
from .shadow_sim import FALLBACK_EXITS, FEE, SLIP, SIDES, Path as Simulation

RULES = f"{FALLBACK_RULES}-{BRACKET_RULES}-one-share-v1"
SOURCE = "forward_fallback"
_INPUTS = {"webull_sandbox_scan", "webull_sandbox_stream", "webull_sandbox_rest"}


def _observations(path, session, deadline):
    with path.open("rb") as handle:
        while line := handle.readline(4 * 1024**2 + 1):
            if monotonic() >= deadline:
                raise TimeoutError
            if len(line) > 4 * 1024**2 or not line.endswith(b"\n"):
                raise ValueError("invalid observation")
            row = json.loads(line)
            if (row.get("promotion_eligible") is not False or row.get("rules", FALLBACK_RULES) != FALLBACK_RULES
                    or "source" in row and row["source"] not in _INPUTS
                    or any(row.get(k, False) is not False for k in ("delayed", "synthetic", "inferred"))):
                continue
            when = source_time(row["time"])
            if not when or not session.market_open <= when < session.market_close:
                raise ValueError("invalid fallback receipt")
            yield when.astimezone(EASTERN), row


def _events(row, when):
    for symbol, obs in row.get("borrow", {}).items():
        if obs.get("delayed", False) is False:
            yield dict(obs, symbol=symbol, type="borrow")
    # If two events arrive together, a stop print precedes a possible target.
    for kind in ("trade", "quote"):
        for obs in row.get(kind + "s", ()):
            if (entry_report_known(obs, when, max_age_seconds=30) and obs.get("delayed", False) is False
                    and (kind != "quote" or "last" in obs)):
                yield dict(obs, type=kind)


def _replay(path, session, deadline):
    seen, paths = {}, defaultdict(list)
    last_roster = session.market_open
    for when, row in _observations(path, session, deadline):
        if row.get("picks"):
            observed = source_time(row.get("observed_at", when))
            if when < last_roster or not fresh(observed, when, 60):
                raise ValueError("invalid fallback decision time")
            last_roster = when
            for pick in shadow_slots(row["picks"], when, session, seen):
                strategy = pick["strategy"]
                late = pick["clock"] == "after_10"
                # The delayed-entry comparison takes a new signal, never a future
                # quote on the earlier name. Exit comparisons share the first entry.
                arms = ("bracket",) if late else FALLBACK_EXITS
                for arm in arms:
                    if arm == "close_only" and strategy != "paradox":
                        continue
                    candidate = dict(pick, time=when.isoformat(), observed_at=observed.isoformat())
                    position = Simulation(candidate, SOURCE, fallback_exit=arm)
                    position.row.update(strategy=strategy, arm="after_10" if late else arm,
                                        post_entry=row.get("post_entry") is True)
                    paths[pick["symbol"]].append(position)
        for event in _events(row, when):
            event["time"] = when
            for position in paths.get(event["symbol"], ()):
                position.observe(event)
    return [position.result(session.market_close) for cohort in paths.values() for position in cohort]


def _covered(rows, side):
    return {r["time"][:10]: r["net_per_share"] for r in rows
            if r["side"] == side and r["status"] == "closed" and not r["path_gap"]
            and r["borrow"] in ("confirmed", "not_required")}


def _compare(rows):
    """At most one observation per market day in each strategy, arm and direction."""
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        groups[row["strategy"]][row["arm"]].append(row)
    result = {}
    for strategy, variants in groups.items():
        result[strategy] = {}
        for arm, sample in variants.items():
            report = metrics(sample)
            for side in SIDES:
                net = _covered(sample, side)
                report[side]["post_entry_scans"] = sum(r["side"] == side and r.get("post_entry") is True
                                                      for r in sample)
                report[side]["net_win_rate"] = sum(v > 0 for v in net.values()) / len(net) if net else None
                if arm != "bracket":
                    base = _covered(variants["bracket"], side)
                    paired = base.keys() & net.keys()
                    report[side].update(paired_sessions=len(paired), paired_net_delta_per_share=(
                        sum(net[d] - base[d] for d in sorted(paired)) / len(paired) if paired else None))
            result[strategy][arm] = report
    return result


def _signature(path, session):
    stat = path.stat()
    return f"{RULES}|{SLIP}|{FEE}|{session}|{stat.st_size}|{stat.st_mtime_ns}|{stat.st_ctime_ns}"


@replay_calendar()
def build(root: Path, data: Path, now: datetime, *, seconds: float = 30) -> dict:
    """Cache finished sessions, never publish rates from a partially processed archive."""
    deadline = monotonic() + seconds
    directory, cache = data / "fallback", root / "shadow" / "fallback"
    days, pending, invalid, rows = 0, [], [], []
    today = now.astimezone(EASTERN).date()
    for path in sorted(directory.glob("????-??-??.jsonl"), reverse=True):
        try:
            day = date.fromisoformat(path.stem)
            session = get_trading_session(day)
            if not session or now < session.market_close or (today - day).days > 365:
                continue
            target = cache / f"{day}.json"
            if any(p.is_symlink() for p in (directory, path, cache.parent, cache, target,
                                            target.with_suffix(".json.tmp"))):
                raise ValueError("unsafe fallback archive")
            signature = _signature(path, session)
            try:
                saved = read_json(target, {})
            except ValueError:
                saved = {}
            if (not isinstance(saved, dict) or saved.get("signature") != signature
                    or saved.get("promotion_eligible") is not False
                    or not isinstance(saved.get("rows"), list)
                    or not all(r.get("promotion_eligible") is False and r.get("source") == SOURCE
                               for r in saved["rows"])):
                if monotonic() >= deadline:
                    raise TimeoutError
                results = _replay(path, session, deadline)
                if _signature(path, session) != signature:
                    raise TimeoutError
                saved = dict(signature=signature, promotion_eligible=False, rows=results)
                write_json(target, saved, compact=True)
            rows.extend(saved["rows"])
            days += 1
        except TimeoutError:
            pending.append(path.stem)
        except (ValueError, OSError, TypeError, KeyError, AttributeError, ArithmeticError):
            invalid.append(path.stem)
    status = ("incomplete" if invalid else "processing" if pending else
              "audited" if rows else "waiting_for_data")
    return dict(status=status, rules=RULES, promotion_eligible=False, days=days, pending_days=pending,
                invalid_days=invalid, strategies=_compare(rows) if status == "audited" else {},
                method="First observed leader per strategy and direction. A fresh 10am comparison requires "
                       "an earlier leader. One share, 30s entry deadline, sampled sides, 2 bps slippage and "
                       "$0.005 fee per leg. Rates exclude gaps and unverified borrow. Exit alternatives use "
                       "the same first entry. Paired deltas compare with the 3%/2% bracket on shared days. "
                       "No alternate path contributes an eligible session, logger result or promotion.")
