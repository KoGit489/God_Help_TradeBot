"""Opening discovery audit. Never a trade, executable price, or promotion vote.

Keep recorded polls, completed-bar approximations, and the old gap comparator
separate. Decisions are frozen before checking even the existence of a path.
"""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from dataclasses import replace
from datetime import date, datetime, timedelta
from math import isclose, isfinite
from sqlite3 import Error as DatabaseError
from statistics import mean, median
from time import monotonic
from typing import NamedTuple
from zlib import error as CompressionError

from . import candidate_quality, cohort_audit, signal_features
from .locked_validation import digest
from .reach_study import _bounds, _outcome, _prints
from .research import read_json, write_json
from .schedule import EASTERN
from .screen import (MarketSnapshot, PREPOP_MAX_CHANGE_PERCENT, PREPOP_MIN_CHANGE_PERCENT,
                     PREPOP_MIN_RELATIVE_VOLUME, REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE,
                     rank_opening_profiles, reach_ready)
from .selection_signals import (INTERVAL, LOOKBACK, MAX_HISTORY, MIN_HISTORY, REACH_MIN_SESSION_FRACTION,
                                REACH_RULES, SELECTION_RULES, premarket_rejections, reach_cutoff, validate,
                                validate_reach)

RULES = "opening-clock-profile-audit-v5"
CLOCKS = (-15, -5, 0)
SIDES = ("long", "short")


class Label(NamedTuple):
    result: str
    evidence: str
    through: str | None


def _minutes(root, symbol, when, end):
    """Reuse the lab's RTH provenance, edge alignment and conflict checks."""
    folder = root / (symbol + "-M1")
    if folder.is_symlink() or not folder.is_dir():
        return {}
    from .strategy_lab import Budget, LabBudgetExceeded, M1ArchiveBudgetExceeded, _m1_days
    ordinal = when.date().toordinal()
    close = end + INTERVAL
    info = Counter()
    info["stamp_days"] = Counter()
    try:
        rows = _m1_days(folder, symbol, {ordinal: close.hour*60+close.minute}, info, Budget(2))
    except (LabBudgetExceeded, M1ArchiveBudgetExceeded):
        return {}
    packed = rows.get(ordinal, ())
    if info["rejected_pages"]:
        return {}
    minute = when.hour*60 + when.minute
    return {int(packed[i]): tuple(packed[i+1:i+6]) for i in range(0, len(packed), 6)
            if minute <= packed[i] < minute+5}


def label(path, start, end, side, config, *, finer=None):
    """First bracket event on a contiguous prefix. No end-of-day gain inferred."""
    entry = path.get(start.timestamp())
    if entry is None or not config.accepts_price(entry[0]) or start >= end:
        return Label("unmeasured", "missing_or_ineligible_open", None)
    rows = {}
    when = start
    while when < end and (bar := path.get(when.timestamp())) is not None and bar[4] > 0:
        rows[when.timestamp()] = bar
        when += INTERVAL
    short = side == "short"
    result = _outcome(rows, entry[0], config, short=short)
    if result == "neither":
        if when < end:
            return Label("unmeasured", "gap_before_touch", when.isoformat())
        return Label(result, "complete_window", end.isoformat())
    # Find the first decisive bar using the exact incumbent tick convention.
    lo, hi = 1, len(rows)
    ordered = list(rows.items())
    while lo < hi:
        mid = (lo+hi)//2
        if _outcome(dict(ordered[:mid]), entry[0], config, short=short) == "neither":
            lo = mid+1
        else:
            hi = mid
    timestamp, coarse = ordered[lo-1]
    touch = datetime.fromtimestamp(timestamp, EASTERN)
    evidence = "prefix_before_gap" if when < end else "complete_window"
    if result == "ambiguous_stop" and finer is not None:
        fine = finer(touch)
        keys = range(touch.hour*60+touch.minute, touch.hour*60+touch.minute+5)
        if set(fine) == set(keys) and all(fine[k][4] > 0 for k in keys):
            ordered = [fine[k] for k in keys]
            aggregate = (ordered[0][0], max(b[1] for b in ordered), min(b[2] for b in ordered),
                         ordered[-1][3], sum(b[4] for b in ordered))
            if aggregate == coarse:
                resolved = _outcome(dict(zip(keys, ordered)), entry[0], config, short=short)
                if resolved in ("stop", "target"):
                    return Label(resolved, "matched_m1", (touch+INTERVAL).isoformat())
    return Label(result, "same_bar" if result == "ambiguous_stop" else evidence,
                 (touch+INTERVAL).isoformat())


def minute_stamp(root, symbol):
    return [(p.name, p.stat().st_size, p.stat().st_mtime_ns)
            for p in sorted((root / (symbol + "-M1")).glob("*.json"))]


class Frame(NamedTuple):
    day: str
    clock: int
    symbol: str
    price: float
    gap: float
    volume: int
    average: int
    low: float
    high: float
    prior: float | None
    market: float | None
    matched: float | None
    strength: float | None
    history: int
    rejection: tuple[bool | None, bool | None]
    labels: tuple
    premarket_open: float | None = None
    previous_close: float | None = None

    def snapshot(self, when, *, opening=None):
        return MarketSnapshot(
            self.symbol, self.price, self.gap, self.volume, self.average,
            self.price, self.price, self.low, self.high, live_quote_available=False,
            open_price=opening, previous_close=self.previous_close,
            same_time_relative_volume=self.matched, market_relative_strength=self.strength,
            benchmark_return_pct=self.market, selection_asof=when.isoformat(), selection_rules=SELECTION_RULES,
            selection_history_days=self.history, premarket_high_rejected=self.rejection[0],
            premarket_low_rejected=self.rejection[1], prior_session_range=self.prior,
            premarket_range=(self.high/self.low-1)*100, reach_asof=when.isoformat(), reach_rules=REACH_RULES)


class Stock:
    """Chronological accumulator, independent of the existing full-path study."""

    def __init__(self, root, symbol):
        self.root, self.symbol = root, symbol
        self.prior = deque(maxlen=MAX_HISTORY)
        self.frames = []

    def add(self, bell, end, pre, close, path, final, known, config, market):
        history = [(v, r, windows) for t, v, r, windows in self.prior if bell-LOOKBACK <= t < bell]
        daily = [v for v, _, _ in history if v]
        average = round(mean(daily)) if len(daily) >= MIN_HISTORY else 0
        ranges = [r for _, r, _ in history if r is not None]
        prior = median(ranges) if len(ranges) >= MIN_HISTORY else None
        matched = {}
        labels = {}
        for minutes in CLOCKS:
            when = bell + timedelta(minutes=minutes)
            last = pre.get((when-INTERVAL).timestamp())
            if last is None:
                continue
            start_pre = when.replace(hour=4, minute=0)
            bars = [pre[t] for t in sorted(pre) if start_pre.timestamp() <= t <= (when-INTERVAL).timestamp()]
            count = (when-start_pre)/INTERVAL
            volume = sum(b[4] for b in bars)
            if len(bars) == count:
                matched[minutes] = volume
            if not known or close is None or not config.accepts_price(last[3]):
                continue
            low, high = min(b[2] for b in bars), max(b[1] for b in bars)
            values = [p[minutes] for _, _, p in history if minutes in p]
            ratio = benchmark = strength = None
            rejected = (None, None)
            if minutes in matched:
                ratio = volume/mean(values) if len(values) >= MIN_HISTORY else None
                rejected = premarket_rejections(bars)
                if (baseline := market(when)) is not None:
                    benchmark = baseline*100
                    strength = (last[3]/bars[0][0]-1-baseline)*100
            # 09:30 data cannot buy the 09:30 opening print. The delayed
            # comparison has no execution eligibility in the opening window.
            start = bell if minutes < 0 else bell+INTERVAL
            if start not in labels:
                labels[start] = tuple(label(path, start, end, side, config,
                                             finer=lambda t: _minutes(self.root, self.symbol, t, end))
                                      for side in SIDES)
            # This proxy requires an actual 04:00 print. Never substitute
            # an arbitrary first surviving candle or the future 09:30 open.
            first = pre.get(start_pre.timestamp())
            self.frames.append(Frame(bell.date().isoformat(), minutes, self.symbol, last[3],
                                     (last[3]/close[3]-1)*100, int(volume), average, low, high, prior,
                                     benchmark, ratio, strength, len(values), rejected, labels[start],
                                     first[0] if first and first[4] > 0 else None, close[3]))
        if pre or path or final:
            count = (end-bell)/INTERVAL
            daily_total = None
            if len(path) == count and final:
                daily_total = sum(b[4] for b in path.values()) + final[4]
            spread = None
            if bell.timestamp() in path and len(path) >= count*REACH_MIN_SESSION_FRACTION:
                spread = (max(b[1] for b in path.values()) - min(b[2] for b in path.values())) / path[bell.timestamp()][0]*100
            self.prior.append((bell, daily_total, spread, matched))
        return average, labels.get(bell)


def _side(profile):
    return "short" if profile in ("fade", "loser") else "long"


def _cohort(snap, profile):
    if reach_ready(snap):
        return "eligible" if profile else "range_only"
    if snap.prior_session_range is None or snap.premarket_range is None:
        return "unknown_range"
    # Exactly one measured gate passed. Never count unknowns as near misses.
    if snap.prior_session_range >= REACH_MIN_PRIOR_RANGE:
        return "premarket_control"
    if snap.premarket_range >= REACH_MIN_PREMARKET_RANGE:
        return "prior_control"
    return "below_both"


def _boards(snaps, when, source, boards):
    """A dated top-three board and the rank of every observed mover."""
    ranks = {}
    top = dict(time=when.isoformat(), source=source, observed=len(snaps))
    for name, sign in (("gainers", 1), ("losers", -1)):
        board = sorted((s for s in snaps if sign*s.change_percent > 0),
                       key=lambda s: (-sign*s.change_percent, s.symbol))
        ranks.update({s.symbol: (name, i) for i, s in enumerate(board, 1)})
        top[name] = [(s.symbol, s.change_percent) for s in board[:3]]
    if boards is not None and snaps:
        boards.append(top)
    return ranks


def _exclusion(s, config, cohort):
    """First identifiable blocker. Do not infer a missing input from the outcome."""
    if cohort != "range_only":
        return None if cohort == "eligible" else cohort
    if not s.average_volume:
        return "missing_average_volume"
    if s.volume < config.min_average_volume:
        return "low_volume"
    prepop = PREPOP_MIN_CHANGE_PERCENT <= s.change_percent <= PREPOP_MAX_CHANGE_PERCENT
    if s.relative_volume < (PREPOP_MIN_RELATIVE_VOLUME if prepop else config.min_relative_volume):
        return "low_relative_volume"
    if abs(s.change_percent) > config.momentum_max_change_percent:
        return "missing_continuation_open" if s.open_price is None else "continuation_or_profile_gate"
    return "other_profile_gate"


def _freeze(snaps, when, bell, config, source, *, ranks=None):
    """Rank the whole observable board, keeping one row per ticker and poll."""
    candidates, profiles = {}, defaultdict(list)
    for item in rank_opening_profiles(snaps, config, require_reach=False):
        candidates.setdefault(item.candidate.snapshot.symbol, item)
        profiles[item.candidate.snapshot.symbol].append(item.profile)
    # Only an observed or reconstructed subset, never an exchange-wide rank.
    if ranks is None:
        ranks = _boards(snaps, when, source, None)
    by_symbol = {s.symbol: s for s in snaps}
    rank = Counter()
    rows = []
    for symbol in [*candidates, *sorted(by_symbol.keys() - candidates.keys())]:
        s = by_symbol[symbol]
        item = candidates.get(symbol)
        if not item and not reach_ready(s):
            continue
        profile = item.profile if item else None
        side = _side(profile) if profile else None
        gap = "long" if s.change_percent > 0 else "short" if s.change_percent < 0 else "flat"
        cohort = _cohort(s, profile)
        direction = side or (gap if gap in SIDES else None)
        rank[cohort] += 1
        rank[cohort, side] += 1
        board, position = ranks.get(symbol, (None, None))
        rows.append(dict(symbol=symbol, time=when.isoformat(), source=source,
                         entry_proxy=(bell if when < bell else bell+INTERVAL).isoformat(),
                         delayed=when >= bell, board=board, position=position, gap_side=gap,
                         change_percent=s.change_percent,
                         recorded_sources=sorted(set(s.discovery_sources))[:32],
                         profiles=profiles[symbol],
                         exclusion=_exclusion(s, config, cohort), open_price=s.open_price,
                         quality=candidate_quality.main(s, direction, when) if direction else {},
                         profile=profile, side=side, score=item.candidate.score if item else None,
                         cohort=cohort, rank=rank[cohort], side_rank=rank[cohort, side],
                         prior_range=s.prior_session_range, premarket_range=s.premarket_range,
                         average_volume=s.average_volume or None, volume=s.volume, price=s.price,
                         signals=signal_features.main(s, direction) if direction else {}))
    return rows


def _attach(row, labels):
    row["labels"] = {side: Label(*label)._asdict() for side, label in zip(SIDES, labels)}


def _fixed(day, frames, config, boards, *, observations=None):
    bell = _bounds(date.fromisoformat(day))[0]
    rows, counts = [], Counter()
    for clock in CLOCKS:
        when = bell+timedelta(minutes=clock)
        group = {r.symbol: r for r in frames if r.clock == clock}
        snaps, origins = [], {}
        observed = (observations or {}).get(str(clock), {})
        for symbol, frame in group.items():
            if symbol in observed:
                value, stamp = observed[symbol]
                origin = "observed_open" if value is not None else "conflicting_open"
            elif frame.premarket_open is not None:
                value, stamp = frame.premarket_open, when.replace(hour=4, minute=5).isoformat()
                origin = "04:00_m5_proxy"
            else:
                value, stamp, origin = None, None, "unavailable"
            origins[symbol] = origin, stamp
            snaps.append(frame.snapshot(when, opening=value))
            counts["open/"+origin] += 1
        counts["fixed_snapshots"] += len(snaps)
        counts["prior_daily_average"] += sum(bool(s.average_volume) for s in snaps)
        source = when.strftime("%H:%M")
        ranks = _boards(snaps, when, source, boards)
        for row in _freeze(snaps, when, bell, config, source, ranks=ranks):
            row["open_source"], row["open_asof"] = origins[row["symbol"]]
            _attach(row, group[row["symbol"]].labels)
            rows.append(row)
    return rows, counts


def _joined(snapshot, when, archive, cache):
    """Preserve recorded ranges. Fill absent values from completed bars only."""
    validate_reach(validate(snapshot, when), when)
    if snapshot.prior_session_range is not None and snapshot.premarket_range is not None:
        return snapshot, "recorded"
    key = snapshot.symbol, reach_cutoff(when)
    if key not in cache:
        cache[key] = archive.reach(snapshot.symbol, when)
    values = cache[key]
    touched = False
    for field in ("prior_session_range", "premarket_range"):
        before = getattr(snapshot, field)
        after = values[field]
        if before is not None and (after is None or not isclose(before, after, abs_tol=1e-6)):
            return snapshot, "range_conflict"
        touched |= before is None and after is not None
    if not touched:
        return snapshot, "range_missing"
    return validate_reach(replace(snapshot, **values), when), "reconstructed"


def _remember_open(observations, snap, when, bell):
    """Keep only observations already published by each fixed cutoff."""
    value = snap.open_price
    if type(value) not in (float, int) or not isfinite(value) or value <= 0 or when >= bell:
        return
    for clock in CLOCKS:
        if when > bell+timedelta(minutes=clock):
            continue
        board = observations.setdefault(str(clock), {})
        previous = board.get(snap.symbol)
        if previous is None:
            board[snap.symbol] = [value, when.isoformat()]
        elif previous[0] is not None and not isclose(previous[0], value, abs_tol=1e-6):
            board[snap.symbol] = [None, when.isoformat()]


def _recorded(day, scans, archive, root, config, check, *, progress=None, fixed_names=()):
    """First observation in each cohort. A later poll cannot replace a loser."""
    bell, end, _ = _bounds(date.fromisoformat(day))
    progress = {} if progress is None else progress
    rows = progress.setdefault("recorded_rows", [])
    counts = progress["recorded_counts"] = Counter(progress.get("recorded_counts", {}))
    seen = {(r["symbol"], r["cohort"]) for r in rows}
    cache, outcomes = {}, {}
    previous = datetime.fromisoformat(progress["last_poll"]) if progress.get("last_poll") else None
    for stamp, snapshots in scans:
        check()
        progress["offset"] = progress.get("offset", 0) + 1
        if stamp.utcoffset() is None:
            raise ValueError("missing poll timezone")
        when = stamp.astimezone(EASTERN)
        if not bell.replace(hour=9, minute=0) <= when < bell+timedelta(minutes=3):
            continue
        if previous is not None and when <= previous:
            counts["duplicate_or_disordered_poll"] += 1
            continue
        previous = when
        progress["last_poll"] = when.isoformat()
        counts["polls"] += 1
        unique = Counter(s.symbol for s in snapshots)
        # The stored board can contain thousands of rows. Only nominees of
        # the actual profiles can acquire missing range evidence.
        nominees = {item.candidate.snapshot.symbol
                    for item in rank_opening_profiles(snapshots, config, require_reach=False)}
        snaps, origins = [], {}
        for snap in snapshots:
            symbol = snap.symbol
            if unique[symbol] > 1:
                counts["duplicate_symbol"] += 1
                continue
            if symbol in fixed_names and snap.open_price is not None:
                _remember_open(progress.setdefault("observations", {}), snap, when, bell)
            if symbol not in nominees and not reach_ready(snap):
                continue
            progress.setdefault("dependencies", {})[symbol] = None
            if not archive.safe(symbol) or archive.halted(symbol, when):
                counts["excluded_identity_action_or_halt"] += 1
                continue
            try:
                fresh, origin = _joined(snap, when, archive, cache)
            except ValueError:
                counts["invalid_evidence"] += 1
                continue
            origins[symbol] = origin
            snaps.append(fresh)
        market = [s for s in snapshots if unique[s.symbol] == 1 and config.accepts_price(s.price)]
        ranks = _boards(market, when, "recorded", progress.setdefault("boards", []))
        frozen = _freeze(snaps, when, bell, config, "recorded", ranks=ranks)
        for row in frozen:
            symbol = row["symbol"]
            key = (symbol, row["cohort"])
            if key in seen:
                continue
            seen.add(key)
            counts[origins[symbol]] += 1
            row["range_source"] = origins[symbol]
            start = bell if when < bell else bell+INTERVAL
            if (symbol, start) not in outcomes:
                path = _prints(*archive._load(symbol), start, end)
                outcomes[symbol, start] = tuple(
                    label(path, start, end, side, config, finer=lambda t: _minutes(root, symbol, t, end))
                    for side in SIDES)
            _attach(row, outcomes[symbol, start])
            rows.append(row)
    return rows, counts


def sightings(webull):
    from . import history_recovery
    try:
        return history_recovery.sightings(webull)
    except (OSError, ValueError, KeyError, TypeError, DatabaseError):
        return {}


def _supplement(webull, archive, bell, symbol, config, benchmarks):
    """Replay only the dated partition and its 21-day trailing inputs."""
    from .main_research import _market

    def market(when):
        if when not in benchmarks:
            benchmarks[when] = _market(archive, when)
        return benchmarks[when]

    if not archive.safe(symbol):
        return []
    stock = Stock(webull / "bars", symbol)
    times, values = archive._load(symbol)
    days = {datetime.fromtimestamp(t, EASTERN).date() for t in times}
    for session in sorted(days):
        bounds = _bounds(session)
        if not bounds:
            continue
        opening, end, previous = bounds
        pre = _prints(times, values, opening.replace(hour=4, minute=0), opening)
        close = _prints(times, values, previous, previous+INTERVAL).get(previous.timestamp())
        path = _prints(times, values, opening, end)
        final = _prints(times, values, end, end+INTERVAL).get(end.timestamp())
        stock.add(opening, end, pre, close, path, final, opening == bell, config, market)
    return [r for r in stock.frames if not archive.halted(symbol, bell+timedelta(minutes=r.clock))]


def _summarize(rows):
    """Each source has a separate denominator. Never pool clocks or sides."""
    stats = defaultdict(Counter)
    mixed, first, gaps = set(), {}, set()
    for row in rows:
        source, symbol = row["source"], row["symbol"]
        s = stats[source]
        cohort, side = row["cohort"], row["side"]
        s[cohort] += 1
        gap = row["gap_side"]
        if cohort in ("range_only", "eligible") and gap in SIDES and (source, symbol) not in gaps:
            gaps.add((source, symbol))
            s[f"gap_comparator/{gap}/"+row["labels"][gap]["result"]] += 1
            if cohort == "range_only":
                reason = "no_average" if not row["average_volume"] else "other_profile_gate"
                s[f"range_only/{gap}/{reason}"] += 1
        if cohort != "eligible":
            if side:
                s[f"{cohort}/{side}"] += 1
                if cohort in ("prior_control", "premarket_control"):
                    s[f"control/{side}/"+row["labels"][side]["result"]] += 1
            continue
        first.setdefault(source, row["time"])
        if row["time"] == first[source] and row["rank"] == 1 and source not in mixed:
            mixed.add(source)
            s["mixed_winner/"+side+"/"+row["labels"][side]["result"]] += 1
        outcome = row["labels"][side]
        opposite = "short" if side == "long" else "long"
        s[side+"/candidates"] += 1
        s[side+"/"+outcome["result"]] += 1
        s[side+"/"+outcome["evidence"]] += 1
        s[side+"/profile/"+row["profile"]] += 1
        if len(row["profiles"]) > 1:
            s["multiple_profiles"] += 1
        s[side+"/regime/"+row["signals"]["regime"]+"/"+outcome["result"]] += 1
        s["gap_"+row["gap_side"]+"/profile_"+side] += 1
        s["paired/"+side+"/"+outcome["result"]+"/"+row["labels"][opposite]["result"]] += 1
        if row["side_rank"] > 3:
            s[side+"/outside_top_three"] += 1
        if row["delayed"]:
            s[side+"/delayed_only"] += 1
        if row["position"]:
            s[side+"/"+row["board"]+("/top3" if row["position"] <= 3 else "/other")] += 1
        for origin in row["recorded_sources"]:
            s[side+"/source/"+origin] += 1
    for source, s in stats.items():
        for side in SIDES:
            if s[side+"/candidates"]:
                s[side+"/sessions"] = 1
        s["sessions"] = int(bool(s["eligible"]))
    return dict(stats)


def _matched_years(history, totals):
    """Compare first directional winners only to entirely earlier years."""
    prior = Counter()
    for year, groups in sorted(history.items()):
        for (source, side, regime), n in groups.items():
            if prior[source, side, regime]:
                totals[source][side+"/same_regime_in_prior_year"] += n
        prior.update(groups)


def _cached(path, key, signatures=None):
    try:
        item = read_json(path, {})
        if item.get("key") == key and item.get("checksum") == digest([key, item["payload"]]):
            payload = item["payload"]
            if signatures is None or all(signatures.get(s) == v for s, v in payload["dependencies"].items()):
                return payload
    except (OSError, AttributeError, ValueError, KeyError, TypeError):
        pass
    return None


def _save(path, key, payload, signatures=None):
    if signatures is not None:
        payload["dependencies"] = {s: signatures.get(s) for s in payload["dependencies"]}
    write_json(path, dict(key=key, payload=payload, rules=RULES, promotion_eligible=False,
                          checksum=digest([key, payload])), compact=True)


def _day(webull, day, fixed, recorded, earlier, config, progress, check):
    from . import history_recovery
    # The budget boundary is between symbols or complete polls. Never skip
    # the tail of a poll after a timeout with its cursor already committed.
    archive = history_recovery.Archive(webull, day)
    bell = _bounds(date.fromisoformat(day))[0]
    if "added" not in progress:
        recorded_symbols = {r.symbol for r in fixed}
        added = set(history_recovery.symbols(webull, day))
        added.update(recorded_symbols.intersection(history_recovery.symbols(webull, day, trailing=True)))
        added.update(s for s in recorded_symbols if archive.requires_rebuild(s))
        filtered = [r for r in fixed if r.symbol not in added and archive.safe(r.symbol)
                    and not archive.halted(r.symbol, bell+timedelta(minutes=r.clock))]
        known = ({s for s, first in earlier.items() if first < day}
                 | set(history_recovery.listed(webull, day)) | recorded_symbols)
        progress.update(added=sorted(added & known), filtered=filtered, cursor=0,
                        dependencies=dict.fromkeys(added & known), missing={})
    benchmarks = {}
    while progress["cursor"] < len(progress["added"]):
        check()
        symbol = progress["added"][progress["cursor"]]
        supplemental = _supplement(webull, archive, bell, symbol, config, benchmarks)
        progress["filtered"].extend(supplemental)
        if not any(r.clock == -5 for r in supplemental):
            progress["missing"][symbol] = (
                "identity_or_action" if not archive.safe(symbol) else
                "halt" if archive.halted(symbol, bell-INTERVAL) else
                "conflicting_bars" if archive.conflicts.get(symbol) else "missing_or_ineligible_input")
        progress["cursor"] += 1
    frames = [Frame(*r) for r in progress["filtered"]]
    boards = progress.setdefault("boards", [])
    if recorded:
        check()
        polls = history_recovery.scans(webull, day, offset=progress.get("offset", 0))
        _recorded(day, polls, archive, webull/"bars", config, check, progress=progress,
                  fixed_names={f.symbol for f in frames} | {f.symbol for f in fixed})
    check()
    observations = progress.get("observations", {})
    rows, audit = _fixed(day, frames, config, boards, observations=observations)
    merged = set(progress["added"])
    for row in rows:
        row["bar_source"] = "merged_partition" if row["symbol"] in merged else "legacy"
    # Replay the same rule on the pre-merge view. Compare only at 09:25
    # and on the same date, including newly recovered and lost candidates.
    before, _ = _fixed(day, [r for r in fixed if r.clock == -5 and r.symbol in merged],
                       config, None, observations=observations)
    impact = cohort_audit.compare(cohort_audit.states(before),
                                  cohort_audit.states([r for r in rows if r["symbol"] in merged]),
                                  progress["missing"])
    exclusions = cohort_audit.attrition(frames, rows, merged)
    rows.extend(progress.get("recorded_rows", []))
    audit.update(progress.get("recorded_counts", {}))
    audit["mover_boards"] = len(boards)
    return dict(rows=rows, counts=audit, boards=boards, dependencies=progress["dependencies"],
                recovery=impact, exclusions=exclusions, missing=progress["missing"])


def _training(day, item, additions, controls):
    """One fixed pre-open forecast, with separate profile and gap-direction pools."""
    for r in item["rows"]:
        if r["source"] != "09:25" or r["delayed"]:
            continue
        profile = r["cohort"] == "eligible" and r["average_volume"]
        gap_only = r["cohort"] == "range_only"
        side = r["gap_side"] if gap_only else r["side"]
        if side not in SIDES:
            continue
        event = r["labels"][side]
        if r["cohort"] in ("premarket_control", "prior_control"):
            if event["result"] in ("target", "stop", "neither"):
                controls[r["cohort"]+"/"+side][day].append(int(event["result"] == "target"))
        elif profile or gap_only:
            additions.append(dict(day=day, tier="main", symbol=r["symbol"], side=side, time=r["time"],
                strategy=r["profile"] if profile else "range", score=r["score"] if profile else r["volume"],
                population="profile" if profile else "range_only", quality=r.get("quality", {}),
                fixed_rank=r.get("side_rank") if profile else None,
                outcome=event["result"], evidence=event["evidence"], open_source=r.get("open_source"),
                bar_source=r["bar_source"], **r["signals"]))


def _controls(groups):
    """Training-only estimate for each missed gate with prior-date scoring."""
    out = {}
    for label, days in groups.items():
        hits = error = 0.
        n = scored = 0
        for _, values in sorted(days.items()):
            estimate = (hits+1)/(n+2)
            if n >= 10:
                error += mean((v-estimate)**2 for v in values)
                scored += 1
            hits += mean(values)
            n += 1
        out[label] = dict(dates=n, names=sum(map(len,days.values())), scored_dates=scored,
                          prior_estimate=(hits+1)/(n+2), brier=error/scored if scored else None,
                          promotion_eligible=False)
    return out


def report(webull, frames, config, signatures, rules, deadline, *, training=None, first_seen=None):
    """Resume by day. No partial statistics or failures leak to incumbent studies."""
    from . import history_recovery
    output = dict(status="processing", promotion_eligible=False, rules=RULES, covered=0, recomputed=0)
    deadline = min(deadline, monotonic()+20.)
    def check():
        if monotonic() >= deadline:
            raise TimeoutError

    try:
        check()
        recorded = set(history_recovery.days(webull))
        extra = set(history_recovery.days(webull, include_bars=True))
        folder = webull / "opening-archive"
        cached_days = {p.stem for p in folder.glob("????-??-??.json")}
        dates = sorted(set(frames) | extra | cached_days, reverse=True)
        output["days"] = len(dates)
        earlier = sightings(webull)
        # A recovered price or previous close can restore a missing legacy
        # frame. Retain the original dated membership even in its absence.
        for symbol, first in (first_seen or {}).items():
            earlier[symbol] = min(earlier.get(symbol, first), first)
        # A name can have its M5 history only in a recovered partition.
        # Arrival of a matching M1 page must still invalidate its labels.
        signatures = dict(signatures)
        for folder_m1 in (webull/"bars").glob("*-M1"):
            name = folder_m1.name[:-3]
            if name not in signatures and folder_m1.is_dir() and not folder_m1.is_symlink():
                signatures[name] = digest(minute_stamp(webull/"bars", name))
        # Legacy rows already include the exact dated frames and labels.
        # Check only other symbols actually read by each partition so a
        # rolling repair cannot invalidate every day's checkpoint.
        base = digest([RULES, rules, candidate_quality.RULES, cohort_audit.RULES, first_seen])
        totals, counts, history = defaultdict(Counter), Counter(), defaultdict(Counter)
        additions, stamps = [], {}
        recovery, revisions, exclusions = Counter(), Counter(), Counter()
        controls = defaultdict(lambda: defaultdict(list))
        for day in dates:
            check()
            if not _bounds(date.fromisoformat(day)):
                continue
            external = history_recovery.stamp(webull, day)
            stamps[day] = external
            fixed = frames.get(day, [])
            key = digest([base, day, external, fixed])
            path = folder / (day+".json")
            item = _cached(path, key, signatures)
            if item is None or "rows" not in item:
                progress = item or {}
                try:
                    item = _day(webull, day, fixed, day in recorded, earlier, config, progress, check)
                except TimeoutError:
                    _save(path, key, progress, signatures)
                    return output
                if history_recovery.stamp(webull, day) != external:
                    return output
                item["revisions"] = cohort_audit.journal(folder, day, item)
                _save(path, key, item, signatures)
                output["recomputed"] += 1
            counts.update(item["counts"])
            _training(day, item, additions, controls)
            recovery.update(item["recovery"])
            revisions.update(item["revisions"])
            exclusions.update(item["exclusions"])
            for source, values in _summarize(item["rows"]).items():
                totals[source].update(values)
            winners = set()
            for row in item["rows"]:
                key = row["source"], row["side"]
                if row["cohort"] == "eligible" and key not in winners:
                    winners.add(key)
                    regime = row["signals"]["regime"]
                    if regime != "unknown":
                        history[day[:4]][key + (regime,)] += 1
            output["covered"] += 1
        # Never publish a mixed generation if a changed day has already
        # passed its checkpoint in this run.
        for day, value in stamps.items():
            check()
            if history_recovery.stamp(webull, day) != value:
                return output
        _matched_years(history, totals)
        if training is not None:
            training.update(additions=additions)
        output["control_training"] = _controls(controls)
        output["qualification_audit"] = cohort_audit.summary(recovery, revisions, exclusions)
        output.update(status="measured", counts=dict(counts), by_clock={k: dict(v) for k, v in totals.items()},
                      method="One observation per ticker, day, cohort and source. Never sum clocks. "
                             "Fixed windows use prior sightings, completed M5 bars and average volume from "
                             "3–5 full prior regular sessions. Continuation uses an open already observed "
                             "by the cutoff or a separately marked 04:00 print proxy. Recorded polls use "
                             "observed average volume. Only fixed 09:25 profiles can feed auxiliary fitting. "
                             "Each source replays opening profiles before confirmation, borrow and depth. "
                             "Mover boards rank the available subset only. One mixed winner on the first "
                             "eligible poll. A missed range gate forms a separate control group. "
                             "09:30 or later uses a delayed 09:35 proxy outside the opening window. "
                             "A touch before a missing bar is observable. Ambiguous events require matched "
                             "M1 data. No fills, winning closes, promotion sessions or independent votes.")
    except TimeoutError:
        pass
    except (OSError, TypeError, KeyError, ValueError, AttributeError, ArithmeticError, EOFError, DatabaseError,
            CompressionError, IndexError, RecursionError) as exc:
        output.update(status="invalid_archive", error=type(exc).__name__)
    return output
