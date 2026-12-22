"""Bounded supplementary study, with no subscriptions, API calls or order authority.

The existing independent stream already sees candidates beyond the finalists.
Preserve additional nominations before book checks and salvage fresh quotes
from its ring buffer. Never change the original roster or the execution tape.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import json
import logging
from queue import Empty, Full, Queue
from threading import Thread
import shutil

from .alternative_capture import SOURCES
from .execution_evidence import fresh, observed_quote
from .historical_inputs import valid_symbol
from .recorder import SessionRecorder
from .schedule import EASTERN, get_trading_session, opening_entry
from .screen import reach_ready
from .shadow_capture import FREE_FLOOR, ShadowCapture as BaseCapture

LOG = logging.getLogger("god_help_tradebot")
RULES = "auxiliary-nominations-v1"
SIDES = ("long", "short")
PER_SIDE = 8
LIMIT = 2 * 1024**2
ROOT_LIMIT = 512 * 1024**2
RETRY = (1, 2, 4, 8)


def _pack(tier, pick):
    if tier == "main":
        s = pick.candidate.snapshot
        if not reach_ready(s):
            return None
        return dict(symbol=s.symbol, side="short" if pick.profile in ("fade", "loser") else "long",
                    setup=pick.profile, snapshot=SessionRecorder._snapshot_to_dict(s))
    s = pick.snapshot
    if pick.strategy == "paradox":
        return None
    return dict(symbol=s.symbol, side=pick.side, setup=pick.strategy, anchor=pick.price_anchor(),
                evidence=pick.evidence, signal_price=s.price, signal_low=s.day_low, signal_high=s.day_high,
                signal_volume=s.volume, scan_spread_pct=s.spread_percent if s.live_quote_available else None)


def plan(tier, picks):
    """Allocate each direction separately. Freeze leaders, then cover less common setups.

    Use only pre-book rank and setup. Never condition inclusion on a future
    book, realized volatility, outcome, instrument profile, or borrow receipt.
    """
    lanes = {side: [] for side in SIDES}
    seen = set()
    for pick in picks:
        row = _pack(tier, pick)
        if not row or row["side"] not in lanes or not valid_symbol(row["symbol"]) or len(row["symbol"]) > 20:
            continue
        key = row["side"], row["symbol"]
        lane = lanes[key[0]]
        if key in seen or len(lane) >= 3 * PER_SIDE:
            continue
        seen.add(key)
        lane.append(dict(row, rank=len(lane) + 1))
        if all(len(g) == 3 * PER_SIDE for g in lanes.values()):
            break
    selected = {}
    for side, lane in lanes.items():
        keep, extra = lane[:3], lane[3:]
        counts = Counter(r["setup"] for r in keep)
        while extra and len(keep) < PER_SIDE:
            best = min(extra, key=lambda r: (counts[r["setup"]], r["rank"]))
            keep.append(best)
            counts[best["setup"]] += 1
            extra.remove(best)
        selected[side] = keep
    return selected


class Journal:
    """The order loop never waits for disk, retries, or market data."""
    def __init__(self, data, session):
        self.session = session
        self.path = data / "learning" / f"{session.session_date}.jsonl"
        if any(p.is_symlink() for p in (self.path, self.path.parent, data)):
            raise ValueError("unsafe auxiliary archive")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.total = sum(p.stat().st_size for p in self.path.parent.glob("*.jsonl") if not p.is_symlink())
        self.size = self.path.stat().st_size if self.path.exists() else 0
        self.lanes = {}
        if self.size > LIMIT:
            raise OSError("auxiliary day full")
        if self.size:
            with self.path.open("rb") as handle:
                for line in handle:
                    if not line.endswith(b"\n"):
                        raise ValueError("interrupted auxiliary archive")
                    row = json.loads(line)
                    if row.get("event") == "nomination":
                        self.lanes[row["tier"], row["side"]] = row["picks"]
        self.due = {}
        self.latest = {}
        self.missing = Counter()
        self.next_status = session.market_open
        self.retries = self.recovered = 0

    def append(self, **record):
        line = (json.dumps(dict(record, rules=RULES, promotion_eligible=False),
                           separators=(",", ":"), allow_nan=False) + "\n").encode()
        if (len(line) > 512 * 1024 or self.size + len(line) > LIMIT or self.total + len(line) > ROOT_LIMIT
                or shutil.disk_usage(self.path.parent).free < FREE_FLOOR
                or self.path.is_symlink() or self.path.parent.is_symlink()):
            raise OSError("supplementary archive unavailable")
        with self.path.open("ab") as handle:
            handle.write(line)
        self.size += len(line)
        self.total += len(line)

    def nominate(self, when, observed, tier, picks, context):
        if (not fresh(observed, when, 60) or not self.session.market_open <= when < self.session.exit_time
                or tier == "main" and not opening_entry(when)
                or tier == "fallback" and observed < self.session.market_open + timedelta(minutes=15)):
            return
        for side, selected in plan(tier, picks).items():
            if not selected or (tier, side) in self.lanes:
                continue
            self.append(event="nomination", time=when.isoformat(), observed_at=observed.isoformat(),
                        tier=tier, side=side, picks=selected, context=context)
            self.lanes[tier, side] = selected

    def _check(self, symbol, tape, now):
        if now < self.due.get(symbol, self.session.market_open):
            return
        last = self.latest.get(symbol, self.session.market_open - timedelta(microseconds=1))
        # Copy under a non-blocking lock. No waiting for or consuming stream samples.
        if tape is None or not tape.lock.acquire(blocking=False):
            return
        try:
            history = list(tape.recent.get(symbol, ()))
        finally:
            tape.lock.release()
        eligible = [r for r in history if r[0] > last and r[1] <= now and fresh(r[0], now, 30)]
        if not eligible:
            misses = self.missing[symbol]
            self.due[symbol] = now + timedelta(seconds=RETRY[misses] if misses < len(RETRY) else 15)
            self.missing[symbol] += 1
            self.retries += int(misses < len(RETRY))
            return
        stamp, received, source, book = max(eligible, key=lambda r: (r[0], r[1]))
        if (source not in SOURCES or any(r[3] != book for r in eligible if r[0] == stamp)
                or observed_quote(book, received) is None or book["symbol"] != symbol):
            return
        # The normal stream already has ten-second samples. Supplement only
        # the early entry window and recoveries after a near-gap.
        risk = (stamp - last).total_seconds() >= 20 and self.missing[symbol] > 0
        if symbol not in self.latest or risk or now < self.early_until.get(symbol, self.session.market_open):
            self.append(event="book", time=received.isoformat(), saved_at=now.isoformat(),
                        source=source, quotes=[book])
            self.recovered += int(bool(self.missing[symbol]))
        self.latest[symbol] = stamp
        self.missing[symbol] = 0
        self.due[symbol] = now + timedelta(seconds=5 if symbol in self.early_until else 10)

    def tick(self, tape, now, early_until):
        self.early_until = {s: t for s, t in early_until.items() if now < t}
        # Prioritize the lane with the most missing observations. Within a
        # lane the original three always precede the additional candidates.
        ordered = sorted(self.lanes, key=lambda lane: sum(
            fresh(self.latest.get(r["symbol"]), now, 20) for r in self.lanes[lane]) / len(self.lanes[lane]))
        symbols = dict.fromkeys(r["symbol"] for lane in ordered for r in self.lanes[lane])
        for symbol in symbols:
            self._check(symbol, tape, now)
        if self.lanes and now >= self.next_status:
            # Detect an approaching 30s gap before the deadline, even when
            # every symbol on one side currently lacks a book.
            status = {}
            for (tier, side), rows in self.lanes.items():
                fresh_count = sum(fresh(self.latest.get(r["symbol"]), now, 20) for r in rows)
                status[tier + "_" + side] = dict(observed=fresh_count, at_risk=len(rows) - fresh_count)
            self.append(event="coverage", time=now.isoformat(), lanes=status,
                        retries=self.retries, recovered=self.recovered)
            self.next_status = now + timedelta(seconds=20)


class ShadowCapture(BaseCapture):
    """Extra research uses a private bounded queue and a separate writer."""
    def __init__(self, data_dir, config):
        super().__init__(data_dir, config)
        self._expansion = Queue(maxsize=16)
        self._writer = None
        self._attempted = {}
        self._complete = set()
        self._failed = None

    def expand(self, when, observed, tier, picks, context=None):
        if self.stop.is_set() or not picks or tier not in ("main", "fallback"):
            return
        when = when.astimezone(EASTERN)
        key = when.date(), tier
        if (key in self._complete or self._failed == key[0]
                or key in self._attempted and (when-self._attempted[key]).total_seconds() < 1):
            return
        self._attempted[key] = when
        if self._writer is None or not self._writer.is_alive():
            self._writer = Thread(target=self._collect, daemon=True, name="auxiliary-observer")
            self._writer.start()
        try:
            self._expansion.put_nowait((when, observed.astimezone(EASTERN), tier, tuple(picks), context))
        except Full:
            LOG.warning("[auxiliary_gap] research queue full")

    def _collect(self):
        journal = None
        early_until = {}
        while not self.stop.is_set():
            try:
                task = self._expansion.get(timeout=1)
            except Empty:
                task = None
            now = datetime.now(EASTERN)
            try:
                if task and task[0].date() == now.date() and self._failed != now.date():
                    if journal is None or journal.session.session_date != now.date():
                        session = get_trading_session(now.date())
                        if not session:
                            continue
                        journal, early_until = Journal(self.data_dir, session), {}
                    before = set(journal.lanes)
                    journal.nominate(*task)
                    for key in set(journal.lanes) - before:
                        for row in journal.lanes[key]:
                            early_until[row["symbol"]] = now + timedelta(seconds=45)
                    if all((task[2], side) in journal.lanes for side in SIDES):
                        self._complete.add((now.date(), task[2]))
                if journal and now < journal.session.market_close:
                    journal.tick(getattr(self, "execution_tape", None), now, early_until)
            except Exception as error:
                LOG.warning("[auxiliary_gap] suspended for this session (%s)", type(error).__name__)
                self._failed = now.date()
                journal = None

    def close(self):
        super().close()
        if self._writer is not None and self._writer.is_alive():
            self._writer.join(timeout=2)
