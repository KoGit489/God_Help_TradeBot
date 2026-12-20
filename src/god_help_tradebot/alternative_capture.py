"""No-order observations for alternatives at actual paper decision times.

Never poll for data here. A comparison requires a separate, dated book already
received by each checkpoint. These files are outside the execution recorder.
"""
from __future__ import annotations

from collections import Counter, OrderedDict, defaultdict, deque
from datetime import date, datetime, timedelta
import json
import logging
from math import isfinite
from pathlib import Path
from statistics import median
from threading import Lock
from time import monotonic

from .capture_health import gap_path, impaired
from .decision_trace import DecisionTrace
from .execution_evidence import ENTRY_CHAIN_SECONDS, fresh, observed_quote, source_time
from .historical_inputs import valid_symbol
from .schedule import EASTERN, get_trading_session

LOG = logging.getLogger("god_help_tradebot")
RULES = "observed-alternatives-v1"
SOURCES = ("webull_sandbox_stream", "webull_sandbox_rest")
SIDES = ("long", "short")
TIERS = ("main", "fallback")
PHASES = ("rank", "validate", "submit")
MAX_FILE = 1024 * 1024


def _append(path, row):
    if any(p.is_symlink() for p in (path, path.parent, path.parent.parent, path.parent.parent.parent)):
        raise ValueError("unsafe alternate archive")
    line = (json.dumps(dict(row, promotion_eligible=False, rules=RULES),
                       allow_nan=False, separators=(",", ":")) + "\n").encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    if len(line) > 65536 or path.exists() and path.stat().st_size + len(line) + 1 > MAX_FILE:
        raise OSError("alternate archive limit")
    with path.open("a+b") as out:
        if out.tell():
            out.seek(-1, 2)
            if out.read(1) != b"\n":
                out.write(b"\n")
        out.write(line)


def boundary(data, session, event, stamp, cause, count=1):
    """Best effort, bounded separately so a full quote archive can still record a gap."""
    try:
        _append(gap_path(data, session.session_date), dict(event=event, time=stamp.isoformat(),
                                                          cause=cause, count=count))
    except (OSError, ValueError) as error:
        LOG.error("[shadow_gap] unable to write health marker (%s)", type(error).__name__)


def _executable(book, received, session):
    if not isinstance(book, dict) or book.get("delayed", False) is not False:
        return None
    quote = observed_quote(book, received)
    # The closing minute still needs exit observations. Entry comparisons
    # independently require every checkpoint before session.exit_time.
    if quote and session.market_open <= quote.asof <= received < session.market_close:
        return quote


def _nominees(payload, selected):
    """Freeze two alternatives per direction by original rank, never by available depth."""
    seen, counts = set(), Counter()
    rows = [r for r in payload.get("contenders", []) if isinstance(r, dict) and r.get("side") in SIDES
            and type(r.get("rank")) is int and r["rank"] > 0 and isinstance(r.get("symbol"), str)
            and len(r["symbol"]) <= 20 and valid_symbol(r["symbol"])]
    for row in sorted(rows, key=lambda r: (r["rank"], r["symbol"])):
        symbol, side = row["symbol"], row["side"]
        if (symbol, side) in seen or symbol == selected or counts[side] == 2:
            continue
        counts[side] += 1
        seen.add((symbol, side))
        yield dict(symbol=symbol, side=side, rank=row["rank"])


class AlternativeTape:
    """Bounded recent Level 1 observations, separate from sampled full-session files."""

    def __init__(self, session):
        self.session = session
        self.recent = OrderedDict()
        self.lock = Lock()

    def add(self, raw, received, source):
        if source not in SOURCES or (q := _executable(raw, received, self.session)) is None:
            return
        # Whitelist only quote fields. No account identifiers or order details.
        book = dict(symbol=q.symbol, bid=str(q.bid), ask=str(q.ask), last=str(q.last),
                    bid_volume=str(q.bid_volume), ask_volume=str(q.ask_volume),
                    asof=q.asof.isoformat(), reference_price_basis=q.reference_price_basis)
        with self.lock:
            if len(self.recent) >= 64 and q.symbol not in self.recent:
                self.recent.popitem(last=False)
            group = self.recent.setdefault(q.symbol, deque(maxlen=128))
            self.recent.move_to_end(q.symbol)
            group.append((q.asof, received, source, book))

    def _pair(self, symbol, stages):
        with self.lock:
            history = list(self.recent.get(symbol, ()))
        previous = None
        result = []
        for phase, stamp in stages:
            event = dict(stage=phase, time=stamp.isoformat(), book=None)
            # Refuse a conflicting latest tick even if an older price would work.
            available = [item for item in history if item[1] <= stamp and fresh(item[0], stamp, 30)
                         and (previous is None or item[0] > previous)]
            if available:
                best = max(available, key=lambda item: (item[0], item[1]))
                previous = best[0]
                if all(item[3] == best[3] for item in available if item[0] == previous):
                    event.update(book=best[3], received=best[1].isoformat(), source=best[2])
            result.append(event)
        return result

    def record(self, directory, when, payload):
        trace = DecisionTrace(payload, when)
        if trace.gaps or not trace.entry:
            raise ValueError("incomplete decision")
        choice = trace.entry
        if not self.session.market_open <= when < self.session.exit_time:
            return
        stages = []
        for check in payload["stages"]:
            stamp = source_time(check["time"])
            if check["symbol"] == choice["symbol"] and check["book"] and check["stage"] in PHASES:
                stages.append((check["stage"], stamp))
            elif check["book"]:
                self.add(check["book"], stamp, SOURCES[1])
        rows = [dict(c, stages=self._pair(c["symbol"], stages)) for c in _nominees(payload, choice["symbol"])]
        _append(directory / "shadow" / "comparisons" / f"{self.session.session_date}.jsonl",
                dict(time=when.isoformat(), tier="fallback" if choice["fallback"] else "main",
                     symbol=choice["symbol"], side="long" if choice["side"] == "BUY" else "short",
                     alternatives=rows))


def _coverage(row, session, measurements=None):
    """Recheck stored evidence before reporting. Partial sequences cannot count as paired."""
    when = source_time(row["time"])
    if (row.get("promotion_eligible") is not False or row.get("rules") != RULES
            or row["tier"] not in TIERS or row["side"] not in SIDES or not when
            or not session.market_open <= when < session.exit_time or len(row["alternatives"]) > 4):
        raise ValueError("invalid decision")
    stats = Counter()
    seen = set()
    for alternative in row["alternatives"]:
        symbol, side = alternative["symbol"], alternative["side"]
        if (symbol == row["symbol"] or side not in SIDES or (symbol, side) in seen
                or not valid_symbol(symbol) or stats[side, "nominated"] >= 2):
            raise ValueError("invalid alternative")
        seen.add((symbol, side))
        checks = alternative["stages"]
        phases = [step["stage"] for step in checks]
        if (not phases or phases[-1] != "submit" or "validate" not in phases
                or any(p not in PHASES for p in phases) or sorted(phases, key=PHASES.index) != phases):
            raise ValueError("invalid stage sequence")
        stats[side, "nominated"] += 1
        covered, previous, prior = set(), None, None
        first = None
        full = True
        for check in checks:
            at = source_time(check["time"])
            if not fresh(at, when, ENTRY_CHAIN_SECONDS) or prior and prior > at:
                raise ValueError("invalid checkpoint")
            prior = at
            if check["book"] is None:
                full = False
                continue
            received = source_time(check["received"])
            if (check["source"] not in SOURCES or not received or received > at
                    or not (q := _executable(check["book"], received, session))
                    or q.symbol != symbol or not fresh(q.asof, at, 30) or previous and q.asof <= previous):
                raise ValueError("invalid observed depth")
            covered.add(check["stage"])
            previous = q.asof
            if first is None:
                first = q
        for phase in covered:
            stats[side, phase] += 1
        if full:
            # Prepared picks rechecked at the opening may have no intraday ranking phase.
            stats[side, "paired" if "rank" in phases else "paired_rechecks_only"] += 1
            if measurements is not None and "rank" in phases:
                # Same symbol, same side and distinct observations at every checkpoint.
                # Positive movement is adverse for either direction. Visible size is
                # descriptive and is never used to resize an order.
                price, size = (q.ask, q.ask_volume) if side == "long" else (q.bid, q.bid_volume)
                adverse = (price / first.ask - 1) if side == "long" else (1 - price / first.bid)
                values = (float(10000 * adverse), float(20000 * (q.ask - q.bid) / (q.ask + q.bid)),
                          float(price * size))
                if not all(map(isfinite, values)):
                    raise ValueError("invalid observed cost")
                measurements[row["tier"], side].append(values)
    return stats


def report(root, data, now, *, seconds=10):
    """Only completed sessions. The small coverage journal is independent of the raw feed."""
    stop = monotonic() + seconds
    directory = Path(data) / "shadow"
    names = sorted({p.stem for sub in ("comparisons", "health") for p in
                    (directory / sub).glob("????-??-??.jsonl")}, reverse=True)
    counts, gaps, invalid, pending = Counter(), [], [], []
    costs = defaultdict(list)
    today = now.astimezone(EASTERN).date()
    for name in names:
        try:
            day = date.fromisoformat(name)
            session = get_trading_session(day)
            if not session or now < session.market_close + timedelta(minutes=20) or (today-day).days > 365:
                continue
            if impaired(data, day):
                gaps.append(name)
                continue
            if monotonic() >= stop:
                pending.append(name)
                continue
            path = directory / "comparisons" / f"{day}.jsonl"
            if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > MAX_FILE:
                raise ValueError("unsafe comparison archive")
            daily, marks = Counter(), defaultdict(list)
            with path.open("rb") as handle:
                for line in handle:
                    if not line.endswith(b"\n") or len(line) > 65536:
                        raise ValueError("partial decision")
                    row = json.loads(line)
                    measurements = _coverage(row, session, marks)
                    daily.update({(row["tier"], *key): value for key, value in measurements.items()})
                    daily[row["tier"], "decisions"] += 1
            for tier in TIERS:
                for side in SIDES:
                    if daily[tier, side, "paired"]:
                        daily[tier, side, "paired_sessions"] = 1
            # One median per date so sessions with multiple alternatives don't dominate.
            for pair, values in marks.items():
                costs[pair].append(tuple(map(median, zip(*values))))
            counts.update(daily)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, ArithmeticError):
            invalid.append(name)
    keys = ("nominated", *PHASES, "paired", "paired_rechecks_only", "paired_sessions")
    tiers = {t: dict(decisions=counts[t, "decisions"], **{
        s: {k: counts[t, s, k] for k in keys} for s in SIDES}) for t in TIERS}
    status = ("processing" if pending else "incomplete" if invalid or gaps else
              "audited" if counts else "waiting_for_data")

    def execution(pair):
        series = costs[pair]
        fields = ("median_adverse_move_bps", "median_submit_spread_bps", "median_visible_entry_dollars")
        values = map(median, zip(*series)) if series else [None] * len(fields)
        return dict(sessions=len(series), **dict(zip(fields, values)))

    return dict(rules=RULES, promotion_eligible=False, status=status, impaired_days=gaps,
                execution={t: {s: execution((t, s)) for s in SIDES} for t in TIERS},
                invalid_days=invalid, pending_days=pending, **tiers,
                method="Up to two pre-ranked alternate symbols per direction on each paper submission. "
                       "Every paired phase needs a distinct newer book already received by the corresponding "
                       "check. Opening rechecks without a ranking phase are separate. Sessions with known "
                       "recorder interruptions are withheld. Execution statistics are medians of session medians "
                       "on complete rank-to-submit observations. Positive moves are adverse in either direction. "
                       "Observed depth cannot prove a fill or borrow.")
