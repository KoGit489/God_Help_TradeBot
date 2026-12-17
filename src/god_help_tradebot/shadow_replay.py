"""Isolated replay for parallel candidates, independent of account decisions."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from heapq import merge
from itertools import zip_longest
import json
from pathlib import Path
from typing import Iterable

from .backtest import _snapshot_from
from .execution_evidence import fresh, source_time
from .historical_inputs import valid_symbol
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session, replay_calendar
from .screen import rank_opening_profiles, reach_ready
from .shadow_sim import CONFIG, SIDES, simulate


def _rows(path: Path, *, sidecar=False):
    if not path.is_file():
        return
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("unsafe recording")
    with path.open("rb") as handle:
        while line := handle.readline(4 * 1024**2 + 1):
            if len(line) > 4 * 1024**2:
                raise ValueError("oversize observation")
            if not line.endswith(b"\n"):
                break  # can be mid-append
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if not isinstance(row, dict) or sidecar and row.get("promotion_eligible") is not False:
                continue
            if when := source_time(row.get("time")):
                yield when.astimezone(EASTERN), row


def _features(s):
    return {"relative_volume": s.relative_volume, "change_percent": s.change_percent,
            "premarket_range": s.premarket_range, "prior_session_range": s.prior_session_range,
            "matched_volume": s.same_time_relative_volume, "relative_strength": s.market_relative_strength}


def _legacy(snapshots, when, bell):
    # Older recordings have no sidecar. Re-screen only the observed poll, without
    # looking at its subsequent books, winner list or outcome.
    values = []
    for row in snapshots:
        try:
            s = _snapshot_from(row, when=when)
            if valid_symbol(s.symbol) and len(s.symbol) <= 20:
                values.append(s)
        except (ValueError, KeyError, TypeError, OverflowError):
            continue
    for i, item in enumerate(rank_opening_profiles(values, CONFIG, require_reach=False), 1):
        s = item.candidate.snapshot
        yield dict(symbol=s.symbol, side="short" if item.profile in ("fade", "loser") else "long",
                   rank=i, profile=item.profile, time=max(when, bell).isoformat(),
                   observed_at=when.isoformat(), score=item.candidate.score, features=_features(s),
                   reach_ready=reach_ready(s), cohort="archived_scan", promotion_eligible=False)


def _roster(path, sidecar, session, asof):
    roster = {}
    bell = session.market_open
    end = bell + OPENING_WINDOW
    if sidecar.exists():
        for now, row in _rows(sidecar, sidecar=True):
            if now >= end or now > asof:
                break
            if "snapshot" not in row:
                continue
            origin = source_time(row.get("observed_at"))
            symbol, side = row["symbol"], row["side"]
            if (not bell <= now or not valid_symbol(symbol) or len(symbol) > 20 or side not in SIDES
                    or not fresh(origin, now, 60) or row.get("delayed", False) is not False):
                raise ValueError("invalid candidate")
            s = _snapshot_from(row["snapshot"], when=origin)
            if s.symbol != symbol or reach_ready(s) != row["reach_ready"]:
                raise ValueError("inconsistent roster")
            roster.setdefault((symbol, side), {**row, "cohort": "forward", "features": _features(s)})
    else:
        last = []
        for now, row in _rows(path):
            if now >= end or now > asof:
                break
            if now < bell - timedelta(seconds=60) or not row.get("snapshots"):
                continue
            batch = list(_legacy(row["snapshots"], now, bell))
            if now < bell:
                last = batch
                continue
            for candidate in last + batch:
                roster.setdefault((candidate["symbol"], candidate["side"]), candidate)
            last = []
        for candidate in last:
            roster.setdefault((candidate["symbol"], candidate["side"]), candidate)
    return list(roster.values())


def _events(path, symbols, session, asof, *, sidecar=False, delayed=False):
    for now, row in _rows(path, sidecar=sidecar):
        if now > asof:
            break
        if sidecar and (row.get("source") != "webull_sandbox_stream" or row.get("delayed") is not delayed):
            continue
        if not sidecar:
            for symbol, borrow in (row.get("borrow") or {}).items():
                if symbol in symbols and isinstance(borrow, dict):
                    yield {**borrow, "symbol": symbol, "time": now, "type": "borrow"}
        for kind in ("trades", "quotes"):
            for item in row.get(kind, []):
                if not isinstance(item, dict) or item.get("symbol") not in symbols:
                    continue
                stamp = source_time(item.get("asof"))
                if not stamp or not session.market_open <= stamp <= now or stamp >= session.market_close:
                    continue
                if delayed and not timedelta(seconds=30) < now-stamp <= timedelta(minutes=20):
                    continue
                yield {**item, "time": stamp if delayed else now, "type": kind[:-1]}


@replay_calendar()
def replay(data: Path, day: date, asof: datetime) -> dict:
    session = get_trading_session(day)
    path = data / f"{day}.jsonl"
    sidecar = data / "shadow" / path.name
    late = sidecar.parent / "delayed" / path.name
    if not session or asof < session.market_open:
        raise ValueError("session not started")
    candidates = _roster(path, sidecar, session, asof)
    symbols = {r["symbol"] for r in candidates}
    result = dict(day=day.isoformat(), promotion_eligible=False, rows=[], delayed=[])
    if symbols:
        events = merge(_events(path, symbols, session, asof),
                       _events(sidecar, symbols, session, asof, sidecar=True), key=lambda e: e["time"])
        result["rows"] = simulate(candidates, events, asof, source="recorded_books")
        if late.is_file():
            # The delayed tape is only an alternative reconstruction. Never splice
            # its observations into the live path, even if live books are missing.
            events = _events(late, symbols, session, asof, sidecar=True, delayed=True)
            watched = [r for r in candidates if r.get("watched")]
            result["delayed"] = simulate(watched, events, asof, source="delayed_reconstruction")
    return result


def metrics(rows: Iterable[dict]) -> dict:
    """Cluster by day and keep missing entries, gaps and open positions visible."""
    rows = list(rows)
    result = {"promotion_eligible": False, "distinct_sessions": len({r["time"][:10] for r in rows})}
    for side in SIDES:
        sample = [r for r in rows if r["side"] == side]
        closed = [r for r in sample if r["status"] == "closed"]
        # Equal weight per date, so twenty correlated alternatives do not
        # dominate one day with a single opportunity. Report attrition too.
        days = defaultdict(list)
        for row in closed:
            if not row["path_gap"] and row["borrow"] in ("confirmed", "not_required"):
                days[row["time"][:10]].append(row)
        n = len(days)
        result[side] = dict(candidates=len(sample), sessions=len({r["time"][:10] for r in sample}),
                            entry_sessions=len({r["time"][:10] for r in sample if "entry" in r}),
                            covered_sessions=n, covered_paths=sum(map(len, days.values())),
                            equal_day_target_rate=(sum(sum(r["exit"] == "target" for r in group)/len(group)
                                                       for group in days.values()) / n if n else None),
                            equal_day_net_per_share=(sum(sum(r["net_per_share"] for r in group)/len(group)
                                                         for group in days.values()) / n if n else None),
                            overflow=sum(r.get("watched") is False for r in sample),
                            entries=sum("entry" in r for r in sample), closed=len(closed),
                            missing_books=sum(r["status"] == "no_entry_book" for r in sample),
                            unresolved=sum(r["status"] == "unresolved" for r in sample),
                            paths_with_gaps=sum(r["path_gap"] for r in sample),
                            unverified_borrow=sum(r["borrow"] in ("unknown", "denied") for r in sample),
                            exits=dict(Counter(r["exit"] for r in closed)))
    return result


def profiles(rows: list[dict]) -> list[dict]:
    """Fixed calendar periods only. No retrospective signal threshold selection."""
    cohorts = defaultdict(list)
    for row in rows:
        stamp = row["time"]
        quarter = f"{stamp[:4]}-Q{1 + (int(stamp[5:7])-1)//3}"
        tier = "main" if row.get("main") else "comparison"
        cohorts[(quarter, tier, row.get("profile", "unclassified"))].append(row)
    return [{"quarter": q, "tier": tier, "profile": profile, **metrics(items)}
            for (q, tier, profile), items in sorted(cohorts.items())]


def requests(candidates: Iterable[dict]) -> list[dict]:
    """Freeze before observing outcomes. Alternate directions and rotate sessions."""
    buckets = {side: {} for side in SIDES}
    for row in sorted(candidates, key=lambda r: (r["time"], r.get("rank", 0), r["symbol"])):
        queue = buckets[row["side"]].setdefault(row["time"][:10], [])
        queue.append(row)

    def interleave(groups):
        for chunk in zip_longest(*groups):
            yield from (row for row in chunk if row is not None)
    seen, plan = set(), []
    for row in interleave([interleave(q.values()) for q in buckets.values()]):
        key = row["time"][:10], row["symbol"]
        if key not in seen:
            seen.add(key)
            plan.append(dict(day=key[0], symbol=key[1], side=row["side"]))
    return plan
