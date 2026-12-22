"""Bounded, point-in-time market features for the screened universe.

These are *scan* statistics. The volume, price and discovery filters make a
scan different from an exchange-wide index. A past scan may never be repaired
with data received after the nomination. All side-dependent values use 1 as
the favorable direction. Missing evidence is distinct from a flat observation.

Optional data/sectors.json is an object keyed by symbol, e.g.
{"AB": {"sector": "Technology", "available_at": "2025-02-04T09:00:00-05:00"}}.
Only use a verified classification as of the instant it became available.
"""
from __future__ import annotations

from collections import defaultdict, deque
from datetime import date
import json
from math import isfinite, sqrt
from pathlib import Path
from time import monotonic

from .autoscreen import DISCOVERY_REFRESH_SECONDS
from .execution_evidence import entry_report_known, fresh, source_time
from .finalist_models import TARGET
from .historical_inputs import valid_symbol
from .schedule import EASTERN

FIELDS = ("breadth", "sector_strength", "volatility", "co_movement", "leadership", "opportunity")
MAX_SCAN = 512
MIN_PEERS = 5
HISTORY = 8
ERRORS = (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError, OSError, RecursionError)


def _sector(item):
    if (not isinstance(item, dict) or not isinstance(item.get("sector"), str)
            or not item["sector"].strip() or len(item["sector"]) > 64
            or not source_time(item.get("available_at"))
            or any(item.get(k, False) is not False for k in ("synthetic", "inferred", "delayed"))):
        return None
    return item["sector"].strip()


def load_sectors(data):
    """For initialization/offline use only. Sector evidence is always optional."""
    try:
        path = Path(data) / "sectors.json"
        if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 2 * 1024**2:
            return {}
        result = json.loads(path.read_text(encoding="utf8"))
        if (not isinstance(result, dict) or len(result) > 20000
                or any(not valid_symbol(k) or not _sector(v) for k, v in result.items())):
            return {}
        return result
    except ERRORS:
        return {}


def _known(row, when):
    return (not row.get("delay_minutes", 0) and row.get("delayed", False) is False
            and entry_report_known({"asof": when, **row}, when, max_age_seconds=60))


def _read(s, when):
    if isinstance(s, dict):
        if not _known(s, when):
            return None
        values = tuple(s.get(k) for k in ("symbol", "price", "change_percent", "day_low", "day_high", "volume"))
    else:
        values = s.symbol, s.price, s.change_percent, s.day_low, s.day_high, s.volume
    symbol, price, change, low, high, volume = values
    if (not valid_symbol(symbol) or len(symbol) > 20
            or not all(type(x) in (int, float) and isfinite(x) for x in values[1:])
            or not 0 < low <= price <= high or volume <= 0 or not -100 < change <= 1e5):
        return None
    return symbol, price, change, (high - low) / price


def _leaders(groups):
    """Only compare groups supported by at least three peers in the scan."""
    means = {g: sum(v)/len(v) for g, v in sorted(groups.items()) if len(v) >= 3}
    if len(means) < 2 or max(means.values()) <= min(means.values()):
        return {}
    return dict(long=max(means, key=means.get), short=min(means, key=means.get))


def build(snapshots, when, *, sectors=None, previous=()):
    """One deterministic roster. Skip oversize or ambiguous scans instead of sampling by input order."""
    try:
        if when.utcoffset() is None or not 0 < len(snapshots) <= MAX_SCAN:
            return {}
        local = when.astimezone(EASTERN)
        prices, changes, ranges, sectors_at = {}, {}, {}, {}
        sectors = sectors or {}
        industries, bands = defaultdict(list), defaultdict(list)
        for s in snapshots:
            values = _read(s, when)
            if values is None:
                continue
            symbol, price, change, span = values
            if symbol in prices:
                return {}
            prices[symbol], changes[symbol], ranges[symbol] = price, change, span
            record = sectors.get(symbol)
            name = _sector(record)
            if name and source_time(record["available_at"]) <= when:
                sectors_at[symbol] = name
                industries[name].append(change)
            bands["under_5" if price < 5 else "5_to_10" if price < 10 else "10_and_up"].append(change)
        if not prices:
            return {}
        history = []
        last = None
        for p in list(previous)[-HISTORY:]:
            stamp = source_time(p.get("time"))
            if (stamp and stamp.astimezone(EASTERN).date() == local.date()
                    and 10 <= (when - stamp).total_seconds() <= 600 and (not last or stamp > last)):
                history.append(dict(time=p["time"], prices=p["prices"], changes=p["changes"]))
                last = stamp
        leaders = dict(sectors=_leaders(industries), price_bands=_leaders(bands))
        prior = previous[-1].get("leaders", {}) if history and previous[-1].get("time") == history[-1]["time"] else {}
        rotation = {key: [side for side, group in passed.items()
                          if prior.get(key, {}).get(side) and prior[key][side] != group]
                    for key, passed in leaders.items()}
        return dict(time=local.isoformat(), prices=prices, changes=changes, ranges=ranges, sectors=sectors_at,
                    leaders=leaders, rotation=rotation, history=history)
    except ERRORS:
        return {}


class Tracker:
    """Keep poll history for adaptive features and distinct scans for velocity."""
    def __init__(self):
        self.history = deque(maxlen=HISTORY)
        self._discovery = deque(maxlen=3)

    def _track_discovery(self, result, when):
        # Discovery is cached longer than the polling interval. Repeated
        # rosters must neither create new price observations nor roll the
        # timestamp of an acceleration forward. Use the same data in replay.
        if not result:
            self._discovery.clear()
            return
        if self._discovery:
            previous = source_time(self._discovery[-1]["time"])
            if previous > when or previous.date() != when.astimezone(EASTERN).date():
                self._discovery.clear()
        if (not self._discovery or result["prices"] != self._discovery[-1]["prices"]
                or (when - previous).total_seconds() >= DISCOVERY_REFRESH_SECONDS):
            self._discovery.append(dict(time=result["time"], prices=result["prices"]))
        *prior, current = self._discovery
        history = result["history"]
        if (current["time"] == result["time"]
                and [r["time"] for r in prior] == [r["time"] for r in history[-2:]]):
            return
        # Reference poll rows already in the journal. Supply a price map
        # only if an original scan has rotated out of the shorter poll history.
        existing = {r["time"] for r in history}
        extra = []
        for row in prior:
            point = dict(time=row["time"])
            if row["time"] not in existing:
                point["prices"] = {s: v for s, v in row["prices"].items() if s in result["prices"]}
            extra.append(point)
        result["discovery"] = dict(time=current["time"], history=extra)
        # Leave at least 64 KiB of the 512 KiB envelope for nominations.
        # Preserve all original adaptive fields even on very large scans.
        if (any("prices" in row for row in extra)
                and len(json.dumps(result, separators=(",", ":"))) > 448 * 1024):
            result["discovery"]["history"] = []

    def observe(self, snapshots, when, *, sectors=None):
        if not source_time(when):
            return {}
        if self.history:
            prior = source_time(self.history[-1]["time"])
            if prior > when or prior.date() != when.astimezone(EASTERN).date():
                self.history.clear()
        result = build(snapshots, when, sectors=sectors, previous=self.history)
        self._track_discovery(result, when)
        if result and (not self.history or (when - source_time(self.history[-1]["time"])).total_seconds() >= 10):
            self.history.append({k: result[k] for k in ("time", "prices", "changes", "leaders")})
        return result


def discovery_points(context, when):
    """Three consecutive observations, with original clocks on cached polls."""
    if not isinstance(context, dict) or source_time(context.get("time")) != when:
        return ()
    history = context.get("history")
    if not isinstance(history, (tuple, list)):
        return ()
    if "discovery" not in context:
        return (*history[-2:], context) if len(history) >= 2 else ()
    saved = context["discovery"]
    if not isinstance(saved, dict) or not isinstance(saved.get("history"), list) or len(saved["history"]) != 2:
        return ()
    stamp = source_time(saved.get("time"))
    if not stamp or not 0 <= (when - stamp).total_seconds() < DISCOVERY_REFRESH_SECONDS:
        return ()
    known = {r["time"]: r for r in history}
    earlier = [known.get(r["time"]) if set(r) == {"time"} else r for r in saved["history"]]
    return (*earlier, dict(context, time=saved["time"]))


def _correlation(context, symbol):
    """Price changes against equal-weight *other* names present across all observations."""
    series = [*context["history"], context]
    if len(series) < 6 or any(symbol not in p["prices"] for p in series):
        return None
    common = sorted(set.intersection(*(set(p["prices"]) for p in series)) - {symbol})
    if len(common) < MIN_PEERS:
        return None
    x, y = [], []
    for a, b in zip(series, series[1:]):
        if not fresh(source_time(a["time"]), source_time(b["time"]), 120):
            return None
        left, right = a["prices"], b["prices"]
        x.append(right[symbol] / left[symbol] - 1)
        y.append(sum(right[k] / left[k] - 1 for k in common) / len(common))
    mx, my = sum(x)/len(x), sum(y)/len(y)
    scale = sqrt(sum((i-mx)**2 for i in x) * sum((i-my)**2 for i in y))
    if scale <= 1e-14:
        return None
    r = sum((a-mx)*(b-my) for a, b in zip(x, y)) / scale
    return max(0., min(1., .5 + .5*r))


def _rank(moves, symbol, peers):
    return sum((moves[symbol] > moves[k]) + .5*(moves[symbol] == moves[k]) for k in peers)/len(peers)


def fields(context, symbol, side, tier):
    """Six bounded inputs. Opportunity is observed progress in peers, never a probability."""
    result = dict.fromkeys(FIELDS)
    try:
        if (not context or side not in ("long", "short") or tier not in TARGET
                or symbol not in context["changes"]):
            return result
        sign = 1 if side == "long" else -1
        moves = context["changes"]
        peers = sorted(set(moves) - {symbol})
        industry = context["sectors"].get(symbol)
        sector = [k for k in peers if industry and context["sectors"].get(k) == industry]
        scale = 100 * TARGET[tier]
        if len(sector) >= 3:
            delta = sign * (moves[symbol] - sum(moves[k] for k in sector) / len(sector))
            result["sector_strength"] = .5 + .5 * delta / (scale + abs(delta))
        if len(peers) >= MIN_PEERS:
            result["breadth"] = sum((sign*moves[k] > 0) + .5*(moves[k] == 0) for k in peers) / len(peers)
            # Bounded range proxy is robust to a single highly volatile peer.
            result["volatility"] = sum(context["ranges"][k] / (TARGET[tier] + context["ranges"][k])
                                        for k in peers) / len(peers)
            result["opportunity"] = sum(min(1., max(0., sign*moves[k]/scale)) for k in peers) / len(peers)
            result["co_movement"] = _correlation(context, symbol)
            for point in context["history"]:
                prior = point["changes"]
                common = [k for k in peers if k in prior]
                if symbol in prior and len(common) >= MIN_PEERS:
                    result["leadership"] = .5 + .5*sign*(_rank(moves, symbol, common) - _rank(prior, symbol, common))
                    break
        if any(x is not None and not (isfinite(x) and 0 <= x <= 1) for x in result.values()):
            return dict.fromkeys(FIELDS)
        return result
    except ERRORS:
        return dict.fromkeys(FIELDS)


def _rows(path, deadline):
    if not path.exists():
        return
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("unsafe scan data")
    stat = path.stat()
    with path.open("rb") as handle:
        while line := handle.readline(4*1024**2 + 1):
            if monotonic() >= deadline:
                raise TimeoutError
            if len(line) > 4*1024**2 or not line.endswith(b"\n"):
                raise ValueError("malformed scan")
            raw = json.loads(line)
            stamp = source_time(raw["time"])
            if stamp is None:
                raise ValueError("invalid scan time")
            yield stamp, raw
    if stat.st_size != path.stat().st_size or stat.st_mtime_ns != path.stat().st_mtime_ns:
        raise ValueError("unstable scan")


def _clocks(data, day, requests, deadline):
    """The receipt clock can lag the discovery clock (including pre-open to open)."""
    clocks = {}
    for tier in TARGET:
        wanted = {(symbol, side, stamp) for symbol, side, t, stamp in requests if t == tier}
        if not wanted:
            continue
        path = data / ("shadow" if tier == "main" else "fallback") / (day+".jsonl")
        end = max(r[2] for r in wanted)
        for stamp, raw in _rows(path, deadline):
            if stamp > end:
                break
            if tier == "main" and "snapshot" not in raw:
                continue
            for item in ([raw] if tier == "main" else raw.get("picks", [])):
                key = item["symbol"], item["side"], stamp
                if key not in wanted:
                    continue
                observed = source_time(raw.get("observed_at", stamp))
                if not fresh(observed, stamp, 60) or not _known(raw, stamp):
                    raise ValueError("invalid observation")
                clocks[key[0], key[1], tier, stamp] = observed
                wanted.remove(key)
            if not wanted:
                break
        # Without an independent receipt match the caller supplies the original clock.
    return [clocks.get(key, key[3]) for key in requests]


def restore(data, day, requests, *, deadline=float("inf"), sectors=None):
    """Join the latest available scan before each nomination, without using later rows."""
    requests = [tuple(r) for r in requests]
    blank = [dict.fromkeys(FIELDS) for _ in requests]
    if not requests:
        return []
    try:
        data = Path(data)
        if (date.fromisoformat(day).isoformat() != day
                or any(stamp.astimezone(EASTERN).date().isoformat() != day or stamp.utcoffset() is None
                       for _, _, _, stamp in requests)):
            return blank
        if sectors is None:
            sectors = load_sectors(data)
        clocks = _clocks(data, day, requests, deadline)
        tracker = Tracker()
        last = None
        best = [None]*len(requests)
        tail = max(clocks)
        for stamp, raw in _rows(data/(day+".jsonl"), deadline):
            if stamp > tail:
                break
            if not raw.get("snapshots") or not _known(raw, stamp):
                continue
            if stamp.astimezone(EASTERN).date().isoformat() != day or last and stamp < last:
                raise ValueError("misordered context")
            last = stamp
            ctx = tracker.observe(raw["snapshots"], stamp, sectors=sectors)
            for i, limit in enumerate(clocks):
                if fresh(stamp, limit, 60):
                    best[i] = ctx
        return [fields(ctx, *request[:3]) for request, ctx in zip(requests, best)]
    except TimeoutError:
        raise
    except ERRORS:
        return blank
