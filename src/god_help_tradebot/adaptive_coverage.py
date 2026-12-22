"""Independent, training-only recovery of tracked candidates with strict source clocks.

A measured name in an incomplete slate remains an individual example. It
cannot establish a comparison winner, fill an execution gap, supply a missing
borrow approval, enter a logger, or count as a second independent date.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
from heapq import heappop, heappush, merge
import json
from math import isfinite
from pathlib import Path
from time import monotonic

from . import market_context, signal_features
from .adaptive_capture import RULES, PER_SIDE, SIDES
from .alternative_capture import SOURCES
from .backtest import _snapshot_from
from .capture_health import gap_path
from .capture_audit import Delivery, scoped_gaps
from .execution_evidence import entry_report_known, fresh, observed_borrow, observed_quote, source_time
from .fallback import FALLBACK_RULES, MANDATORY, OBSERVE, STRATEGIES
from .forward_finalists import WAIT, _known, _label
from .historical_inputs import valid_symbol
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session
from .screen import reach_ready
from .shadow_sim import Path as Simulation

ERRORS = (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, OSError, RecursionError)
MAX_ROW = 4 * 1024**2
MAX_EXTERNAL = 32 * 1024**2
JITTER = timedelta(seconds=3)


def _signature(path):
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent)):
        raise ValueError("unsafe auxiliary path")
    if not path.exists():
        return None
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _rows(path, deadline):
    if _signature(path) is None:
        return
    with path.open("rb") as handle:
        while raw := handle.readline(MAX_ROW + 1):
            if monotonic() >= deadline:
                raise TimeoutError
            if not raw.endswith(b"\n") or len(raw) > MAX_ROW:
                raise ValueError("invalid auxiliary observation")
            row = json.loads(raw)
            if not isinstance(row, dict):
                raise ValueError("invalid auxiliary observation")
            yield row


def _external(path):
    """Optional operator-pinned book feed. Never let it authorize a short."""
    if not _signature(path):
        return None
    manifest = path.with_suffix(".json")
    if (_signature(path)[0] > MAX_EXTERNAL or not _signature(manifest) or _signature(manifest)[0] > 4096):
        raise ValueError("unverified supplemental archive")
    profile = json.loads(manifest.read_bytes())
    name = profile["source"]
    known = date.fromisoformat(profile["available_day"])
    if (profile["day"] != path.stem or profile["authorized_for_research"] is not True
            or known.isoformat() != profile["available_day"] or not path.stem <= known.isoformat()
            or known > datetime.now(EASTERN).date()
            or type(name) is not str or not name.strip() or name in SOURCES or len(name) > 64
            or sha256(path.read_bytes()).hexdigest() != profile["sha256"]):
        raise ValueError("unverified supplemental source")
    return profile


def _context(context, observed, symbol, side, tier):
    if context:
        stamp = source_time(context.get("time"))
        history = [source_time(r.get("time")) for r in context.get("history", ())]
        if (not fresh(stamp, observed, 60) or len(history) > market_context.HISTORY
                or any(not fresh(t, stamp, 600) or t >= stamp for t in history)
                or history != sorted(set(history))):
            context = None
    return market_context.fields(context, symbol, side, tier)


def _candidate(tier, row, when, observed, session, rank, context, source):
    from . import candidate_quality
    symbol, side = row["symbol"], row["side"]
    if (not valid_symbol(symbol) or len(symbol) > 20 or side not in SIDES
            or type(rank) is not int or rank < 1 or not fresh(observed, when, 60)
            or not session.market_open <= when < session.exit_time):
        raise ValueError("invalid nomination")
    payload = row["snapshot"] if tier == "main" else row["evidence"]
    if any(not _known(r) or not entry_report_known({"asof": observed, **r}, observed, max_age_seconds=60)
           for r in (payload, row)):
        raise ValueError("unverified nomination")
    if tier == "main":
        snap = _snapshot_from(payload, when=observed)
        if not reach_ready(snap) or snap.symbol != symbol or when + WAIT >= session.market_open + OPENING_WINDOW:
            raise ValueError("invalid main input")
        fields = signal_features.main(snap, side)
        assessment = candidate_quality.main(snap, side, observed, context)
    else:
        setup = row.get("strategy", row.get("setup"))
        lo, price, hi = (row.get("signal_" + field) for field in ("low", "price", "high"))
        if (setup not in STRATEGIES or setup == "paradox" or observed < session.market_open + OBSERVE
                or setup == "participation" and observed < session.market_open + MANDATORY
                or not all(type(x) in (int, float) and isfinite(x) for x in (lo, price, hi))
                or not 0 < lo <= price <= hi):
            raise ValueError("invalid fallback input")
        fields = signal_features.fallback_raw(row, observed)
        assessment = candidate_quality.fallback_raw(row, observed, context)
    if not any(fields[k] is not None for k in signal_features.FIELDS):
        raise ValueError("no decision inputs")
    return dict(symbol=symbol, side=side, rank=rank, tier=tier, day=session.session_date.isoformat(),
                time=when.isoformat(), observed_at=observed.isoformat(), source=source,
                anchor=row.get("anchor") if tier == "fallback" else None,
                promotion_eligible=False, auxiliary=True, assessment=assessment,
                **fields, **_context(context, observed, symbol, side, tier))


def _nominations(files, session, tier, deadline, counts):
    """Prefer the original sidecar. Do not backfill open slots from a later scan."""
    result = {}
    for stream in (tier, "learning"):
        expanded = stream == "learning"
        first, seen = {}, set()
        legacy = defaultdict(list)
        for record in _rows(files[stream], deadline):
            if expanded:
                if (record.get("rules") != RULES or record.get("event") != "nomination"
                        or record.get("tier") != tier):
                    continue
            elif tier == "main" and (record.get("main") is not True or not record.get("snapshot")):
                continue
            elif tier == "fallback" and (record.get("post_entry", False) is not False or not record.get("picks")
                                         or record.get("rules", FALLBACK_RULES) != FALLBACK_RULES
                                         or record.get("source") != "webull_sandbox_scan"):
                continue
            when = source_time(record["time"]).astimezone(EASTERN)
            observed = source_time(record["observed_at"]).astimezone(EASTERN)
            if (record.get("promotion_eligible") is not False or not _known(record)
                    or not entry_report_known({"asof": when, **record}, when, max_age_seconds=60)):
                counts["unverified_scan"] += 1
                continue
            if when > session.market_open + OPENING_WINDOW and tier == "main":
                continue
            for item in (record["picks"] if expanded or tier == "fallback" else [record]):
                side, symbol = item["side"], item["symbol"]
                if expanded:
                    rank = item["rank"]
                elif tier == "fallback":
                    rank = item["evidence"].get("side_rank")
                    if rank is None or item.get("strategy") == "paradox":
                        continue
                else:
                    rank = item.get("side_slot", item["rank"])
                if first.setdefault(side, observed) != observed:
                    continue
                if type(rank) is not int or rank < 1:
                    continue
                if tier == "main" and not expanded and "side_slot" not in item:
                    # Legacy rank is the global profile ordinal, not the
                    # direction's slot. Record all ordinals before filtering.
                    legacy[side].append(rank)
                elif rank > (3*PER_SIDE if expanded else PER_SIDE):
                    continue
                if (side, symbol) in seen or (side, rank) in seen:
                    raise ValueError("ambiguous candidate order")
                seen.update(((side, symbol), (side, rank)))
                try:
                    candidate = _candidate(tier, item, when, observed, session, rank,
                                           record.get("context") if expanded else None, stream)
                except ERRORS:
                    counts["invalid_input"] += 1
                    continue
                key = side, symbol
                sources = item.get("discovery_sources", (item.get("snapshot") or {}).get("discovery_sources"))
                if (isinstance(sources, list) and len(sources) <= 32
                        and all(isinstance(s, str) and 0 < len(s) <= 64 for s in sources)):
                    candidate["discovery_sources"] = sorted(set(sources))
                if not expanded:
                    candidate["watched"] = item.get("watched") is True
                if key in result:
                    if candidate["observed_at"] == result[key]["observed_at"]:
                        result[key].update({k: candidate[k] for k in market_context.FIELDS})
                        # Only use the expansion's acceleration when both copies
                        # agree on the actual inputs at this observation.
                        original, extra = result[key]["assessment"], candidate["assessment"]
                        if all(original[k] == extra[k] for k in ("range_pct", "used_pct", "target_price",
                                                                  "directional_change_pct", "remaining")):
                            result[key]["assessment"] = extra
                        if "discovery_sources" in candidate:
                            result[key]["discovery_sources"] = candidate["discovery_sources"]
                else:
                    result[key] = candidate
        for side, ordinals in legacy.items():
            positions = {v: i for i, v in enumerate(sorted(ordinals), 1)}
            for key, row in list(result.items()):
                if row["side"] == side:
                    row["rank"] = positions[row["rank"]]
                    if row["rank"] > PER_SIDE:
                        del result[key]
    return result


def _events(stream, path, symbols, session, deadline, counts, external, audit):
    """Merge by receipt clock. Reorder bounded writer jitter without backdating any book."""
    queue, index = [], 0
    jitter = timedelta(seconds=30) if stream == "learning" else JITTER
    last = session.market_open
    for row in _rows(path, deadline):
        market = row.get("quotes") or row.get("trades") or row.get("borrow")
        if not market and not any(row.get(k) for k in ("event", "short_evidence", "picks", "short_request",
                                                        "short_fill", "halted", "volatility_pauses", "provider_gaps")):
            continue
        when = source_time(row["time"]).astimezone(EASTERN)
        if not session.market_open <= when < session.market_close:
            continue
        if (not _known(row) or stream != "primary" and row.get("promotion_eligible") is not False
                or stream == "learning" and row.get("rules") != RULES
                or "available_at" in row and not fresh(source_time(row["available_at"]), when, 30)):
            counts["unverified_source"] += 1
            continue
        if stream != "supplemental":
            audit.observe(stream, row, when)
        if not market:
            continue
        if (stream == "learning" and row.get("event") not in ("book", "barrier")
                or stream in ("main", "fallback", "learning") and row.get("source") not in SOURCES
                or stream == "supplemental" and (row.get("source") != external["source"] or "available_at" not in row)):
            counts["unverified_source"] += 1
            continue
        items = [(item.get("symbol"), item, key[:-1]) for key in ("quotes", "trades")
                 for item in row.get(key, []) if isinstance(item, dict)]
        if stream in ("primary", "fallback"):
            items.extend((symbol, item, "borrow") for symbol, item in (row.get("borrow") or {}).items())
        for symbol, item, kind in items:
            if symbol not in symbols:
                continue
            if kind == "borrow" and isinstance(item, dict) and item.get("shortable") is True:
                # A conflicting zero or malformed quantity cannot authorize
                # even an auxiliary one-share test. Explicit denials still apply.
                qty = item.get("permitted_quantity", item.get("quantity", 1))
                if type(qty) is not int or qty <= 0:
                    item = dict(item, shortable=False)
                    counts["unusable_borrow_quantity"] += 1
            if (not _known(item) or not entry_report_known(item, when, max_age_seconds=86400 if kind == "borrow" else 30)
                    or kind == "borrow" and observed_borrow(item, when) is None
                    or kind == "quote" and observed_quote(item, when) is None
                    or kind != "borrow" and source_time(item["asof"]) < session.market_open
                    or "available_at" in row and source_time(item["asof"]) > source_time(row["available_at"])):
                counts["invalid_" + kind] += 1
                continue
            if when < last - jitter:
                # A previously emitted event may now be out of order. Do
                # not omit a stop or manufacture a target by sorting it away.
                raise ValueError("excessive receipt jitter")
            if when < last:
                counts["reordered"] += 1
            last = max(last, when)
            if kind == "quote" and stream != "supplemental":
                audit.book(observed_quote(item, when), when, row.get("source"))
            index += 1
            item = dict(item, type=kind, symbol=symbol, time=when)
            heappush(queue, (when, ("borrow", "trade", "quote").index(kind), index, stream, item))
            if len(queue) > 4096:
                raise ValueError("excessive auxiliary burst")
            while queue and queue[0][0] < last - jitter:
                yield heappop(queue)
    while queue:
        yield heappop(queue)


def _measure(files, roster, session, tier, deadline, counts, external, audit):
    from .selection_review import audit_outcome
    outcomes = {}
    trials = defaultdict(list)
    for candidate in roster.values():
        start = source_time(candidate["time"])
        if tier == "main":
            start += WAIT + timedelta(microseconds=1)
        sim = Simulation(dict(candidate, time=start.isoformat()), "auxiliary",
                         fallback_exit="bracket" if tier == "fallback" else None)
        trials[candidate["symbol"]].append((candidate, sim))
    streams = [_events(name, path, trials, session, deadline, counts, external, audit) for name, path in files.items()
               if name not in ("manifest", "health", "writer") and (name != "supplemental" or external)]
    conflicts, last = set(), {}
    for when, _, _, stream, item in merge(*streams, key=lambda t: t[:2]):
        symbol = item["symbol"]
        if item["type"] == "quote":
            q = observed_quote(item, when)
            key = (q.bid, q.ask, q.last, q.bid_volume, q.ask_volume, q.reference_price_basis)
            if symbol in last:
                stamp, prior = last[symbol]
                if q.asof == stamp:
                    if key != prior:
                        conflicts.add(symbol)
                    else:
                        counts["duplicate_book"] += 1
                    continue
                if q.asof < stamp:
                    counts["stale_book"] += 1
                    continue
            last[symbol] = q.asof, key
        counts[stream + "_events"] += 1
        for _, trial in trials[symbol]:
            if "exit" not in trial.row:
                trial.observe(item)
    rows = []
    bias = {s: {k: dict(offered=0, measured=0) for k in ("first_three", "additional")} for s in SIDES}
    for symbol, paths in trials.items():
        for candidate, trial in paths:
            stats = bias[candidate["side"]]["first_three" if candidate["rank"] <= 3 else "additional"]
            stats["offered"] += 1
            result = trial.result(session.market_close)
            label = _label(result, "conflicting_books" if symbol in conflicts else audit.reason(candidate, result))
            audit.finish(candidate, result, label)
            audit_outcome(outcomes, candidate, label)
            # Never train on the result of the quality check itself.
            candidate.pop("assessment", None)
            if label["outcome"] == "unmeasured":
                counts[label["attrition"]] += 1
            else:
                stats["measured"] += 1
                rows.append(dict(candidate, outcome=label["outcome"], net_return=label["net_return"],
                                 available_day=external["available_day"] if external else candidate["day"]))
    for group in bias.values():
        for b in group.values():
            b["missing_rate"] = 1 - b["measured"]/b["offered"] if b["offered"] else None
    return rows, bias, outcomes


def recover(data, day, tier, *, deadline=float("inf"), include_supplemental=True):
    """Run for a closed date only. Supplemental examples can supply weak priors only."""
    counts = Counter()
    result = dict(status="missing", promotion_eligible=False, rows=[], coverage=dict(counts=counts))
    try:
        d = date.fromisoformat(day)
        session = get_trading_session(d)
        if tier not in ("main", "fallback") or d.isoformat() != day or not session:
            raise ValueError("invalid auxiliary request")
        if datetime.now(EASTERN) < session.market_close + timedelta(minutes=20):
            return dict(result, status="pending")
        data = Path(data)
        filename = day + ".jsonl"
        files = {k: data / folder / filename for k, folder in (
            ("main", "shadow"), ("fallback", "fallback"), ("primary", "."), ("learning", "learning"),
            ("supplemental", "supplemental"))}
        if include_supplemental:
            files["manifest"] = files["supplemental"].with_suffix(".json")
        else:
            del files["supplemental"]
        files["health"] = gap_path(data, day)
        files["writer"] = data / "learning" / "health" / filename
        before = [_signature(p) for p in files.values()]
        cutoffs = scoped_gaps(data, session)
        if cutoffs is None:
            return dict(result, status="impaired")
        roster = _nominations(files, session, tier, deadline, counts)
        if not roster:
            return result
        external = _external(files["supplemental"]) if include_supplemental else None
        audit = Delivery(roster, session, cutoffs)
        rows, bias, outcomes = _measure(files, roster, session, tier, deadline, counts, external, audit)
        if before != [_signature(p) for p in files.values()]:
            raise ValueError("observation changed during recovery")
        result["coverage"].update(offered=len(roster), measured=len(rows), by_direction=bias,
                                  quality_outcomes=outcomes, audit=audit.report())
        return dict(result, status="audited", rows=rows)
    except TimeoutError:
        return dict(result, status="processing")
    except ERRORS as error:
        return dict(result, status="invalid", error=type(error).__name__)
