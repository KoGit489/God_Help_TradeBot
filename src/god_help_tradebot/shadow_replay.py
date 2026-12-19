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
from .capture_health import impaired
from .execution_evidence import fresh, source_time
from .excursions import overview
from .historical_inputs import valid_symbol
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session, replay_calendar
from .screen import rank_opening_profiles, reach_ready
from .shadow_sim import CONFIG, SIDES, Path as ShadowPath, simulate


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
        # Keep any parent-record quality flags available to the stricter
        # finalist audit without changing the established replay's inputs.
        flags = {}
        if (any(row.get(k, False) is not False for k in ("synthetic", "inferred", "delayed"))
                or row.get("delay_minutes", 0)
                or "available_at" in row and not fresh(source_time(row["available_at"]), now, 86400)):
            flags["unverified_record"] = True
        if not sidecar:
            for symbol, borrow in (row.get("borrow") or {}).items():
                if symbol in symbols and isinstance(borrow, dict):
                    yield {**borrow, **flags, "symbol": symbol, "time": now, "type": "borrow"}
        for kind in ("trades", "quotes"):
            for item in row.get(kind, []):
                if not isinstance(item, dict) or item.get("symbol") not in symbols:
                    continue
                stamp = source_time(item.get("asof"))
                if not stamp or not session.market_open <= stamp <= now or stamp >= session.market_close:
                    continue
                if delayed and not timedelta(seconds=30) < now-stamp <= timedelta(minutes=20):
                    continue
                yield {**item, **flags, "time": stamp if delayed else now, "type": kind[:-1]}


DELAYS = (5, 15, 30)


def simulate_delays(candidates, events, asof):
    """Delay each entry from its first executable book. Require a new source tick after the delay."""
    positions = defaultdict(dict)
    for candidate in candidates:
        symbol, side = candidate["symbol"], candidate["side"]
        if source_time(candidate["time"]) > asof:
            continue
        if side in positions[symbol]:
            raise ValueError("duplicate shadow candidate")
        positions[symbol][side] = (candidate, ShadowPath(candidate, "recorded_books"), {})
    for event in events:
        stamp = source_time(event.get("time"))
        if not stamp or stamp > asof:
            continue
        for candidate, original, trials in positions.get(event.get("symbol"), {}).values():
            original.observe(event)
            if original.entry and not trials:
                for delay in DELAYS:
                    start = original.entered + timedelta(seconds=delay)
                    if start >= original.deadline:
                        trials[delay] = None
                        continue
                    trial = ShadowPath({**candidate, "time": start.isoformat()}, "recorded_books")
                    trial.locate = original.locate
                    trials[delay] = trial
            for trial in trials.values():
                if trial is None:
                    continue
                if event["type"] == "borrow" and stamp < trial.start:
                    # A newer observed denial while waiting supersedes an earlier approval.
                    if trial.short:
                        trial.locate = event
                else:
                    trial.observe(event)
    results = []
    for group in positions.values():
        for candidate, original, trials in group.values():
            row = original.result(asof)
            if original.short and original.instrument:
                row["short_evidence"] = original.instrument
            row["entry_delays"] = {str(d): p.result(asof) if p else {"status": "outside_window"}
                                   for d, p in trials.items()}
            results.append(row)
    return results


def delay_study(rows):
    """Compare only same-symbol, same-side pairs with two independently covered paths."""
    def covered(r):
        return (not r.get("impaired") and r["status"] == "closed" and not r["path_gap"]
                and r["borrow"] in ("confirmed", "not_required"))

    report = {"promotion_eligible": False, "origin": "first_executable_book", "unit": "one_share"}
    for delay in DELAYS:
        result = report[str(delay)] = {}
        for side in SIDES:
            pairs = [(r, r["entry_delays"][str(delay)]) for r in rows
                     if r["side"] == side and str(delay) in r.get("entry_delays", {})]
            valid = [(r, t) for r, t in pairs if covered(r) and covered(t)]
            left = metrics(r for r, _ in valid)[side]
            right = metrics(t for _, t in valid)[side]
            result[side] = dict(entries=len(pairs), paired_paths=len(valid), sessions=left["covered_sessions"],
                                statuses=dict(Counter("impaired" if r.get("impaired") or t.get("impaired")
                                                      else t["status"] for r, t in pairs)),
                                baseline_target_rate=left["equal_day_target_rate"],
                                delayed_target_rate=right["equal_day_target_rate"],
                                net_change_per_share=(right["equal_day_net_per_share"] - left["equal_day_net_per_share"]
                                                      if valid else None))
    return report


@replay_calendar()
def replay(data: Path, day: date, asof: datetime) -> dict:
    from .forward_finalists import REPLAY_ERRORS, Review, invalid
    from .opportunity import decision_context

    session = get_trading_session(day)
    path = data / f"{day}.jsonl"
    sidecar = data / "shadow" / path.name
    late = sidecar.parent / "delayed" / path.name
    if not session or asof < session.market_open:
        raise ValueError("session not started")
    candidates = _roster(path, sidecar, session, asof)
    symbols = {r["symbol"] for r in candidates}
    result = dict(day=day.isoformat(), promotion_eligible=False, rows=[], delayed=[])
    result["decision_context"] = decision_context(_rows(path), session, asof)
    # Run the delayed, forward-only contest once on closed sessions. Keep the
    # ordinary first-book paths and all archived or delayed replays separate.
    contest = None
    if symbols:
        events = merge(_events(path, symbols, session, asof),
                       _events(sidecar, symbols, session, asof, sidecar=True), key=lambda e: e["time"])
        if asof >= session.market_close and sidecar.is_file():
            try:
                contest = Review(candidates, session, _rows(path), data / "fundamentals" / path.name)
                events = contest.events(events)
            except REPLAY_ERRORS:
                result["decision_context"]["forward_finalists"] = invalid()
        result["rows"] = simulate_delays(candidates, events, asof)
        if late.is_file():
            # The delayed tape is only an alternative reconstruction. Never splice
            # its observations into the live path, even if live books are missing.
            events = _events(late, symbols, session, asof, sidecar=True, delayed=True)
            watched = [r for r in candidates if r.get("watched")]
            result["delayed"] = simulate(watched, events, asof, source="delayed_reconstruction")
    # A recorder interruption can remove a stop or target even when the remaining
    # quotes appear continuous. Retain the observations but censor every trial.
    result["impaired"] = impaired(data, day)
    if contest:
        try:
            result["decision_context"]["forward_finalists"] = contest.result(asof, result["impaired"])
        except REPLAY_ERRORS:
            result["decision_context"]["forward_finalists"] = invalid()
    for row in result["rows"] + result["delayed"]:
        for trial in (row, *row.get("entry_delays", {}).values()):
            trial["impaired"] = result["impaired"]
            if result["impaired"]:
                trial["path_gap"] = True
    return result


def metrics(rows: Iterable[dict]) -> dict:
    """Cluster by day and keep missing entries, gaps and open positions visible."""
    rows = list(rows)
    result = {"promotion_eligible": False, "distinct_sessions": len({r["time"][:10] for r in rows})}
    for side in SIDES:
        sample = [r for r in rows if r["side"] == side]
        closed = [r for r in sample if r["status"] == "closed" and not r.get("impaired")]
        # Equal weight per date, so twenty correlated alternatives do not
        # dominate one day with a single opportunity. Report attrition too.
        days = defaultdict(list)
        for row in closed:
            if not row["path_gap"] and row["borrow"] in ("confirmed", "not_required"):
                days[row["time"][:10]].append(row)
        n = len(days)
        eligible = [r for group in days.values() for r in group]
        stops = [r["post_stop"] for r in eligible if "post_stop" in r]
        missed = [r for r in eligible if r["exit"] != "target"]
        positive = [r for r in missed if r["exit"] == "closing_minute" and r["net_per_share"] > 0]
        progress = []
        for row in positive:
            if row.get("entry") and row.get("target"):
                distance = abs(float(row["target"]) - float(row["entry"]))
                if distance:
                    progress.append(min(1., row["net_per_share"] / distance))
        outcomes = dict(missed_targets=len(missed), positive_closes=len(positive),
                        positive_close_rate=len(positive) / len(missed) if missed else None,
                        net_target_fraction=sum(progress) / len(missed)
                        if missed and len(progress) == len(positive) else None)
        result[side] = dict(closing_outcomes=outcomes, excursions=overview(r.get("excursions") for r in eligible),
                            post_stop=dict(paths=len(stops),
                                           followed_to_close=sum(r["session_complete"] for r in stops),
                                           observed_later_targets=sum(r["later_target_touch"] for r in stops)),
                            candidates=len(sample), sessions=len({r["time"][:10] for r in sample}),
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
                            impaired_paths=sum(bool(r.get("impaired")) for r in sample),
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
