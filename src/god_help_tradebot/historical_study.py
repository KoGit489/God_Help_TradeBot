"""Incremental, price-only comparison shared by the research reports.

Never import these aggregates into an entry decision, a parameter search or a
promotion test. The roster can include names discovered after the dates being
studied. Real execution evidence has a separate inventory and fingerprint.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic
from typing import Callable

from .historical_inputs import valid_symbol
from .history_backfill import roster_hash, tracked_through
from .reach_study import SIDES, STUDY_VERSION, audit_both, merge_reports
from .research import read_json, write_json
from .schedule import EASTERN
from .selection_signals import REACH_RULES


def collection(root: Path) -> dict:
    state = read_json(root / "backfill.json", {})
    followup = read_json(root / "tracking" / "backfill.json", {})
    return {**{k: state.get(k) for k in ("status", "started", "updated", "symbols", "roster_hash", "sides", "bars", "pages", "empty",
                                         "days", "windows", "attempts", "bytes")},
            "followup": {**{k: followup.get(k) for k in ("status", "updated", "through", "bars", "days", "pages", "bytes")},
                         "remaining": len(followup.get("jobs", [])), "tracked_through": tracked_through(followup)},
            "remaining": len(state.get("jobs", [])), "with_data": len(state.get("counts", {})),
            "symbols_with_failures": len(state.get("failures", {})), "promotion_eligible": False}


def _stamp(roots: tuple[Path, ...], name: str, seen: str | None) -> str:
    digest = sha256(f"{STUDY_VERSION}|{REACH_RULES}|{name}|{seen}".encode())
    for i, base in enumerate(roots):
        directory = base / f"{name}-M5"
        for f in sorted(directory.glob("*.json.gz" if base.name == "backfill-bars" else "*.json")):
            stat = f.stat()
            digest.update(f"{i}/{f.name}:{stat.st_size}:{stat.st_mtime_ns};".encode())
    return digest.hexdigest()


def _intact(directory: Path, expected: dict, seen: dict) -> bool:
    """Do not silently publish a smaller sample if a directory or page disappears."""
    if expected.get("remaining") or expected.get("through") != expected.get("tracked_through"):
        return False
    pages = size = 0
    for path in directory.glob("*-M5/*.json.gz"):
        if path.parent.name[:-3] not in seen or path.parent.is_symlink() or path.is_symlink():
            return False
        pages += 1
        size += path.stat().st_size
    return pages == (expected["pages"] or 0) and size == (expected["bytes"] or 0)


def refresh(root: Path, *, seconds: float = 45, clock: Callable = monotonic) -> dict:
    """Resume by ticker. Publish rates only after all names for the same input snapshot finish."""
    deadline = clock() + seconds
    start = collection(root)
    destination = root / "backfill-study.json"
    if not start["symbols"]:
        return {}
    roster = read_json(root / "backfill-roster.json")
    seen = {item["symbol"]: item["first_seen"] for item in roster}
    if (len(seen) != len(roster) or len(roster) != start["symbols"]
            or start["roster_hash"] and start["roster_hash"] != roster_hash(roster)):
        raise ValueError("inconsistent historical roster")
    legacy, forward, extra, tracking = roots = tuple(
        root / s for s in ("bars", "forward-bars", "backfill-bars", "tracking/backfill-bars"))
    old = {p.name[:-3] for p in legacy.glob("*-M5") if p.is_dir()}
    names = sorted({p.name[:-3] for base in roots for p in base.glob("*-M5")
                    if p.is_dir() and not p.is_symlink() and valid_symbol(p.name[:-3])})
    # Avoid spending the hourly budget recalculating partial windows mid-download.
    terminal = ("finished", "finished_with_gaps")
    finished = (start["status"] in terminal and not start["remaining"]
                and start["followup"]["status"] in (*terminal, None))
    work = names if finished else [name for name in names if name not in seen]
    cache = root / "backfill-cache"
    stamps = {}
    invalid = []
    if finished:
        for directory, expected in ((extra, start), (tracking, start["followup"])):
            if not _intact(directory, expected, seen):
                invalid.append([directory.relative_to(root).as_posix(), "manifest_mismatch"])
    updated = 0
    for name in work:
        if clock() >= deadline:
            break
        try:
            stamp = _stamp(roots, name, seen.get(name))
            path = cache / (sha256(name.encode()).hexdigest()[:20] + ".json")
            try:
                item = read_json(path, {})
            except ValueError:
                item = {}
            if item.get("signature") != stamp or "parts" not in item:
                report = audit_both(legacy, supplemental=forward, backfill=extra, tracking=tracking,
                                    symbols=[name], first_seen=seen)
                if _stamp(roots, name, seen.get(name)) != stamp:
                    break
                write_json(path, {"signature": stamp, "parts": report}, compact=True)
                updated += 1
            stamps[name] = (stamp, path)
        except (ValueError, OSError, KeyError, TypeError, EOFError, OverflowError) as error:
            invalid.append([name, type(error).__name__])
    status = "collecting" if not finished else "processing"
    if invalid:
        status = "incomplete_pages"
    payload = {"version": STUDY_VERSION, "rules": REACH_RULES, "promotion_eligible": False,
               "generated_at": datetime.now(timezone.utc).isoformat(), "collection": start, "total": len(names),
               "covered": len(stamps), "recomputed": updated, "status": status, "invalid": invalid,
               "sample_note": "Observed scan and mover-board universe, subject to selection, delisting, "
                              "corporate action and missing-bar biases. No historical spread, fills or borrow."}
    if finished and not invalid and names and len(stamps) == len(names):
        def parts(subset):
            for name in subset:
                stamp, path = stamps[name]
                item = read_json(path)
                if item["signature"] != stamp:
                    raise ValueError("historical cache changed during audit")
                yield item["parts"]

        combined = merge_reports(parts(names))
        added = merge_reports(parts([n for n in names if n in seen and n not in old]))
        freeze = datetime.fromisoformat(start["started"]).astimezone(EASTERN).date().isoformat()
        later = merge_reports(parts([n for n in names if n in seen]), after=freeze,
                              through=start["followup"]["tracked_through"] or freeze)
        if (collection(root) == start
                and all(_stamp(roots, n, seen.get(n)) == stamps[n][0] for n in names)):
            fingerprint = sha256("".join(stamps[n][0] for n in names).encode()).hexdigest()
            payload.update(status="measured", fingerprint=fingerprint, combined=combined, new_tickers=added,
                           frozen_date=freeze, fixed_roster_followup=later)
    write_json(destination, payload)
    return payload


def summary(root: Path) -> dict:
    """Expose only coverage and descriptive comparisons, never reusable order or logger labels."""
    try:
        info = collection(root)
        if not info["symbols"]:
            return {}
        result = {"promotion_eligible": False, "collection": info, "status": "pending"}
        study = read_json(root / "backfill-study.json", {})
        if (study.get("version") != STUDY_VERSION or study.get("rules") != REACH_RULES
                or study.get("promotion_eligible") is not False or study.get("collection") != info):
            return result
        result.update({k: study[k] for k in ("status", "covered", "total", "generated_at", "sample_note")})
        if result["status"] == "measured":
            result["fingerprint"] = study["fingerprint"]
            result["frozen_date"] = study["frozen_date"]
            for cohort in ("combined", "new_tickers", "fixed_roster_followup"):
                result[cohort] = {}
                for side in SIDES:
                    item = study[cohort][side]
                    result[cohort][side] = {k: item[k] for k in ("baseline", "gated", "distinct_symbols",
                                                                     "premarket_continuation")}
                    result[cohort][side]["after_first_seen"] = item["after_first_seen"]["gated"]
        return result
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        return {"promotion_eligible": False, "status": "invalid_study"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("research/webull"))
    parser.add_argument("--seconds", type=int, default=300)
    args = parser.parse_args()
    refresh(args.root, seconds=args.seconds)
    print(json.dumps(summary(args.root), indent=2, allow_nan=False))
