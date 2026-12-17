"""Build a price-only request list from the last completed premarket candle.

Ticker discovery dates are annotations. The archive is a selected universe,
including dates before a ticker was known. Never use these rows as recorded
decisions, executed trades or promotion evidence.
"""
from __future__ import annotations

from bisect import bisect_left
from datetime import date, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from time import monotonic

from .config import BotConfig, regular_session_strategy
from .historical_inputs import valid_symbol
from .historical_study import _intact, _stamp, collection
from .history_backfill import roster_hash
from .reach_study import _prints
from .research import read_json, write_json
from .schedule import EASTERN, get_trading_session, replay_calendar
from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
from .selection_signals import INTERVAL, SelectionArchive


def _candidates(archive: SelectionArchive, config: BotConfig, symbol: str, first_seen: str | None):
    times, values = archive._load(symbol)
    i = 0
    while i < len(times):
        local = datetime.fromtimestamp(times[i], EASTERN)
        day = local.date()
        tomorrow = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
        i = bisect_left(times, tomorrow.timestamp(), lo=i+1)
        session = get_trading_session(day)
        if session is None:
            continue
        bell = session.market_open
        # A missing 09:25 print cannot be replaced with an opening print.
        last = _prints(times, values, bell - INTERVAL, bell).get((bell - INTERVAL).timestamp())
        if not last or not config.accepts_price(last[3]):
            continue
        pre = _prints(times, values, bell.replace(hour=4, minute=0), bell)
        # Cheap prefilter before the full shared historical reach calculation.
        if (max(r[1] for r in pre.values()) / min(r[2] for r in pre.values()) - 1) * 100 < REACH_MIN_PREMARKET_RANGE:
            continue
        previous = day - timedelta(days=1)
        while (prior := get_trading_session(previous)) is None:
            previous -= timedelta(days=1)
        end = prior.market_close
        close = _prints(times, values, end - INTERVAL, end).get((end - INTERVAL).timestamp())
        if not close or close[3] == last[3]:
            continue
        evidence = archive.reach(symbol, bell)
        if ((evidence["prior_session_range"] or 0) >= REACH_MIN_PRIOR_RANGE
                and (evidence["premarket_range"] or 0) >= REACH_MIN_PREMARKET_RANGE):
            yield {"symbol": symbol, "side": "long" if last[3] > close[3] else "short", "time": bell.isoformat(),
                   "first_seen": first_seen, "premarket_close": last[3], "previous_close": close[3],
                   "source": "preopen_m5", "promotion_eligible": False, **evidence}


def build(webull: Path, *, seconds: float = 60) -> dict:
    """Resume by ticker and return the full list only for a stable archive."""
    deadline = monotonic() + seconds
    report = {"status": "processing", "promotion_eligible": False, "covered": 0, "recomputed": 0, "rows": []}
    legacy, forward, extra, tracking = roots = tuple(
        webull / s for s in ("bars", "forward-bars", "backfill-bars", "tracking/backfill-bars"))
    info = collection(webull)
    for directory, manifest in ((extra, info), (tracking, info["followup"])):
        if manifest["status"] not in (None, "finished", "finished_with_gaps"):
            return {**report, "reason": "collecting"}
    roster = read_json(webull / "backfill-roster.json", [])
    seen = {item["symbol"]: date.fromisoformat(item["first_seen"]).isoformat() for item in roster}
    if (len(seen) != len(roster) or info["symbols"] is not None and len(seen) != info["symbols"]
            or info["roster_hash"] and roster_hash(roster) != info["roster_hash"]
            or info["remaining"] or not _intact(extra, info, seen) or not _intact(tracking, info["followup"], seen)):
        return {**report, "reason": "inconsistent_archive"}

    def names():
        return sorted({p.name[:-3] for root in roots for p in root.glob("*-M5")
                       if p.is_dir() and not p.is_symlink() and valid_symbol(p.name[:-3])})

    symbols = names()
    report["total"] = len(symbols)
    archive = SelectionArchive(legacy, supplemental=forward, backfill=extra, tracking=tracking)
    config = regular_session_strategy(BotConfig())
    override = Path("exchange_calendar.json")
    calendar = sha256(override.read_bytes() if override.exists() else b"").hexdigest()
    rules = (f"preopen-v1|{config.min_symbol_price}|{config.max_symbol_price}|"
             f"{REACH_MIN_PREMARKET_RANGE}|{REACH_MIN_PRIOR_RANGE}|{calendar}|")
    rows, signatures = [], {}
    with replay_calendar():
        for name in symbols:
            if monotonic() >= deadline:
                return report
            signature = _stamp(roots, name, seen.get(name))
            key = sha256(name.encode()).hexdigest()[:20]
            path = webull / "preopen-cache" / (key + ".json")
            try:
                item = read_json(path, {})
            except ValueError:
                item = {}
            if not isinstance(item, dict) or item.get("signature") != rules + signature or not isinstance(item.get("rows"), list):
                candidates = list(_candidates(archive, config, name, seen.get(name)))
                if _stamp(roots, name, seen.get(name)) != signature:
                    return report
                item = {"signature": rules + signature, "rows": candidates}
                write_json(path, item, compact=True)
                report["recomputed"] += 1
            signatures[name] = signature
            rows.extend(item["rows"])
            report["covered"] += 1
    if (info != collection(webull) or symbols != names()
            or any(_stamp(roots, n, seen.get(n)) != signatures[n] for n in symbols)):
        return report
    report.update(status="measured", rows=sorted(rows, key=lambda r: (r["time"], r["symbol"])))
    return report
