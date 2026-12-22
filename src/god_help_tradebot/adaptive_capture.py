"""Bounded supplementary study, with no extra subscriptions, API calls or order authority.

The existing independent stream already sees candidates beyond the finalists.
Preserve additional nominations before book checks and salvage fresh quotes
from its ring buffer. Never change the original roster or the execution tape.
"""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
import errno
from itertools import zip_longest
import json
import logging
from queue import Empty, Full, Queue
from threading import Thread
import shutil
from time import monotonic

from .alternative_capture import SOURCES, boundary
from .capture_audit import LIMIT, ROOT_LIMIT, heartbeat, writer_boundary
from .execution_evidence import fresh, observed_quote, source_time
from .historical_inputs import valid_symbol
from .recorder import SessionRecorder
from .schedule import EASTERN, get_trading_session, opening_entry
from .screen import reach_ready
from .shadow_capture import (FREE_FLOOR, MAX_DELAY, HEARTBEAT_SECONDS, WRITER_RETRIES,
                             CaptureDay, ShadowCapture as BaseCapture, _Stream, _StorageLimit, _sample)

LOG = logging.getLogger("god_help_tradebot")
RULES = "auxiliary-nominations-v1"
SIDES = ("long", "short")
PER_SIDE = 8
RETRY = (1, 2, 4, 8)
# Preserve space for nominations, status and stop/target events on quiet feeds.
# No ticker can spend another ticker's share of incidental recovery samples.
BOOK_BYTES = 24 * 1024


def _pack(tier, pick):
    if tier == "main":
        s = pick.candidate.snapshot
        if not reach_ready(s):
            return None
        return dict(symbol=s.symbol, side="short" if pick.profile in ("fade", "loser") else "long",
                    setup=pick.profile, snapshot=SessionRecorder._snapshot_to_dict(s),
                    discovery_sources=list(getattr(s, "discovery_sources", ())))
    s = pick.snapshot
    if pick.strategy == "paradox":
        return None
    return dict(symbol=s.symbol, side=pick.side, setup=pick.strategy, anchor=pick.price_anchor(),
                discovery_sources=list(getattr(s, "discovery_sources", ())),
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


class _ObserverStream(_Stream):
    """Copy verified messages before the normal ten-second sampling loses a crossing.

    One private, bounded mailbox per nominated instrument. No added subscriptions,
    writes, waits or sharing of account data with the callback.
    """
    def __init__(self, config, day, events, observer):
        super().__init__(config, day, events)
        self.observer = observer

    def _receive(self, client, topic, message):
        super()._receive(client, topic, message)
        if topic not in ("quote", "tick") or client is not self.client or self.observer.stop.is_set():
            return
        try:
            symbol = message.basic.symbol
            channel = self.observer._channels.get(symbol)
            if not channel:
                return
            when = datetime.now(EASTERN)
            state = getattr(message.basic, "trading_status", None)
            kind = {"HALTED": "halted", "LULD": "volatility_pauses",
                    "VOLATILITY_PAUSE": "volatility_pauses"}.get(state)
            sample = _sample(topic, message, when, self.day.session, self.day.stream_roster())
            if sample and not sample[1]:
                channel.put_nowait((sample[0], kind))
        except Full:
            self.observer._overflow.setdefault(symbol, when)
        except Exception:
            # No supplemental observation may stop normal delivery.
            self.observer._bad_messages += 1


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
        self.trials = {}
        self.delivered = set()
        self.interruptions = {}
        self.profile_times = {}
        self.profile_until = {}
        self.subscriptions = None
        self.dropped = set()
        self.book_bytes = Counter()
        if self.size > LIMIT:
            raise OSError("auxiliary day full")
        if self.size:
            with self.path.open("rb") as handle:
                for line in handle:
                    if not line.endswith(b"\n"):
                        raise ValueError("interrupted auxiliary archive")
                    row = json.loads(line)
                    if row.get("rules") != RULES or row.get("promotion_eligible") is not False:
                        raise ValueError("unverified auxiliary archive")
                    if row.get("event") == "nomination":
                        self._start(source_time(row["time"]), row["tier"], row["side"], row["picks"])
                    elif row.get("event") in ("book", "barrier"):
                        self.sample(row, restoring=True)
                        if row["event"] == "book":
                            self.book_bytes[row["quotes"][0]["symbol"]] += len(line)
                    elif row.get("event") == "gap":
                        self.dropped.update(row["symbols"])
        self.due = {}
        self.latest = {}
        self.missing = Counter()
        self.next_status = session.market_open
        self.retries = self.recovered = 0

    def _start(self, when, tier, side, picks):
        from .forward_finalists import WAIT
        from .shadow_sim import Path as Simulation
        self.lanes[tier, side] = picks
        start = when + WAIT + timedelta(microseconds=1) if tier == "main" else when
        if tier == "main" and not opening_entry(start):
            return
        for row in picks:
            path = Simulation(dict(row, time=start.isoformat()), "auxiliary",
                              fallback_exit="bracket" if tier == "fallback" else None)
            self.trials.setdefault(row["symbol"], []).append(path)
            if side == "short":
                self.profile_until[row["symbol"]] = when + timedelta(minutes=2)

    def sample(self, record, kind=None, *, restoring=False):
        """Run the same one-share exit calculation used by the offline observer.

        Save only the first quote, simulated entry, trigger and exit. A tick
        through a stop latches it. Only a later executable book prices it.
        """
        quote = bool(record.get("quotes"))
        item = record["quotes" if quote else "trades"][0]
        symbol, when = item["symbol"], source_time(record["time"])
        event = dict(item, time=when, type="quote" if quote else "trade")
        is_stream = record.get("source") == SOURCES[0]
        keep = quote and is_stream and symbol not in self.delivered
        if quote and is_stream:
            self.delivered.add(symbol)
        if kind and not restoring and self.interruptions.get(symbol) != kind:
            self.append(event="interruption", symbol=symbol, time=when.isoformat(), kind=kind)
            self.interruptions[symbol] = kind
        crossings = []
        for path in self.trials.get(symbol, ()):
            if "exit" in path.row:
                continue
            prior = path.entry, path.triggered
            path.observe(event)
            keep |= prior != (path.entry, path.triggered) or "exit" in path.row
            reason = path.row.get("exit")
            if not prior[1] and (path.triggered or reason in ("target", "stop")):
                crossings.append(dict(tier="fallback" if path.policy else "main", side=path.row["side"],
                                      kind=reason or "stop"))
        if keep and not restoring:
            self.append(event="barrier", time=when.isoformat(), source=record["source"], symbols=[symbol],
                        crossings=crossings,
                        **({"quotes": [item]} if quote else {"trades": [item]}))

    def drain(self, channels, overflow, now):
        # A burst in one name must not exhaust another lane's allotment.
        for symbol in list(overflow):
            stamp = overflow.pop(symbol)
            if symbol not in self.dropped:
                self.append(event="gap", time=stamp.isoformat(), symbols=[symbol], reason="stream_overflow")
                self.dropped.add(symbol)
        for symbol, channel in channels.items():
            for _ in range(channel.maxsize):
                try:
                    record, kind = channel.get_nowait()
                except Empty:
                    break
                if now - source_time(record["time"]) <= timedelta(seconds=25):
                    self.sample(record, kind)
                elif symbol not in self.dropped:
                    self.append(event="gap", time=record["time"], symbols=[symbol], reason="stream_backlog")
                    self.dropped.add(symbol)

    def verify(self, stream, profiles, now):
        if stream is not None and stream.day.session == self.session:
            watched = tuple(sorted(self.trials.keys() & stream.day.stream_roster().keys()))
            acknowledged = tuple(s for s in watched if s in stream.subscribed)
            if self.subscriptions != (watched, acknowledged):
                self.append(event="subscription", time=now.isoformat(), watched=watched, acknowledged=acknowledged)
                self.subscriptions = watched, acknowledged
        if profiles:
            # Read only the already populated cache. Profiles never become approved locates here.
            facts = {}
            for symbol, row in profiles.latest(now, list(self.profile_until)).items():
                # Keep every change, and every renewal in the decision window.
                # A later unchanged profile is sampled every two minutes. The
                # original expiry always applies, with no inferred extension.
                prior = self.profile_times.get(symbol)
                state = row["status"], row["shortable"], row.get("easy_to_borrow")
                if prior and (prior[0] == row["available_at"] or (
                        prior[1] == state and now >= self.profile_until[symbol]
                        and now < prior[2] + timedelta(minutes=2))):
                    continue
                facts[symbol] = row
                self.profile_times[symbol] = row["available_at"], state, now
            if facts:
                self.append(event="profile", time=now.isoformat(), short_evidence=facts)

    @staticmethod
    def _encode(record):
        return (json.dumps(dict(record, rules=RULES, promotion_eligible=False),
                           separators=(",", ":"), allow_nan=False) + "\n").encode()

    def append(self, **record):
        line = self._encode(record)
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
            self._start(when, tier, side, selected)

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
        if self.book_bytes[symbol] < BOOK_BYTES and (
                symbol not in self.latest or risk or now < self.early_until.get(symbol, self.session.market_open)):
            entry = dict(event="book", time=received.isoformat(), saved_at=now.isoformat(),
                         source=source, quotes=[book])
            before = self.size
            self.append(**entry)
            self.book_bytes[symbol] += self.size - before
            self.sample(entry, restoring=True)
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
        symbols = dict.fromkeys(r["symbol"] for group in zip_longest(*(self.lanes[k] for k in ordered))
                                for r in group if r)
        for symbol in symbols:
            self._check(symbol, tape, now)
        if now >= self.next_status:
            # Detect an approaching 30s gap before the deadline, even when
            # every symbol on one side currently lacks a book.
            status = {}
            for (tier, side), rows in self.lanes.items():
                fresh_count = sum(fresh(self.latest.get(r["symbol"]), now, 20) for r in rows)
                status[tier + "_" + side] = dict(observed=fresh_count, at_risk=len(rows) - fresh_count,
                                                  delivered=sum(r["symbol"] in self.delivered for r in rows))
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
        self._channels = {}
        self._overflow = {}
        self._stream = None
        self._bad_messages = 0
        self._started_day = None

    def tick(self, when):
        super().tick(when)
        local = when.astimezone(EASTERN)
        if (not self.stop.is_set() and self.day == local.date() and self._started_day != self.day
                and self._failed != self.day):
            session = get_trading_session(self.day)
            if session.market_open <= local < session.market_close:
                # Keep a heartbeat even for an empty first scan or a restart
                # after the day's trade. Restore the existing nominations.
                try:
                    self._queue((local, local, "main", (), None))
                    self._started_day = self.day
                except RuntimeError:
                    LOG.warning("[auxiliary_gap] observer startup unavailable")

    def expand(self, when, observed, tier, picks, context=None):
        if self.stop.is_set() or not picks or tier not in ("main", "fallback"):
            return
        when = when.astimezone(EASTERN)
        key = when.date(), tier
        if (key in self._complete or self._failed == key[0]
                or key in self._attempted and (when-self._attempted[key]).total_seconds() < 1):
            return
        self._attempted[key] = when
        self._queue((when, observed.astimezone(EASTERN), tier, tuple(picks), context))

    def _queue(self, task):
        if self._writer is None or not self._writer.is_alive():
            self._writer = Thread(target=self._collect, daemon=True, name="auxiliary-observer")
            self._writer.start()
        try:
            self._expansion.put_nowait(task)
        except Full:
            LOG.warning("[auxiliary_gap] research queue full")

    def _pulse(self, now, state, journal=None):
        try:
            heartbeat(self.data_dir, now, state, dropped=len(journal.dropped) if journal else 0,
                      bad_messages=self._bad_messages, buffered=sum(c.qsize() for c in self._channels.values()))
        except (OSError, ValueError):
            LOG.warning("[auxiliary_gap] heartbeat unavailable")

    def _boundary(self, when, event, journal):
        try:
            writer_boundary(self.data_dir, when, event, journal.trials if journal and event == "gap" else ())
        except (OSError, ValueError):
            LOG.error("[auxiliary_gap] independent writer marker unavailable")

    def _collect(self):
        journal = None
        early_until = {}
        task = interrupted = session = None
        mark_resume = False
        attempts = 0
        while not self.stop.is_set():
            if task is None and interrupted is None:
                try:
                    task = self._expansion.get(timeout=.25 if self._channels else 1)
                except Empty:
                    pass
            now = datetime.now(EASTERN)
            if session is not None and session.session_date != now.date():
                journal = session = interrupted = None
                attempts, self._bad_messages = 0, 0
                self._channels, self._overflow, early_until = {}, {}, {}
            if task and (task[0].date() != now.date() or self._failed == now.date()):
                task = None
            try:
                if (task or interrupted) and journal is None:
                    session = get_trading_session(now.date())
                    if not session:
                        task = interrupted = None
                        continue
                    journal = Journal(self.data_dir, session)
                    mark_resume = (self.data_dir / "learning" / "health" / f"{now.date()}.jsonl").exists()
                    if interrupted:
                        if journal.trials:
                            journal.append(event="gap", time=interrupted.isoformat(), reason="writer_retry",
                                           symbols=list(journal.trials), resumed=now.isoformat())
                        interrupted = None
                        LOG.info("[auxiliary_recovered] resumed attempt=%d", attempts)
                if task:
                    before = set(journal.lanes)
                    journal.nominate(*task)
                    for key in set(journal.lanes) - before:
                        for row in journal.lanes[key]:
                            early_until[row["symbol"]] = now + timedelta(seconds=45)
                    if all((task[2], side) in journal.lanes for side in SIDES):
                        self._complete.add((now.date(), task[2]))
                    task = None
                if journal and now < journal.session.market_close:
                    for symbol in journal.trials:
                        if symbol not in self._channels:
                            self._channels[symbol] = Queue(maxsize=128)
                    journal.drain(self._channels, self._overflow, now)
                    pulse = now >= journal.next_status
                    if pulse:
                        journal.verify(self._stream, self.profiles, now)
                    journal.tick(getattr(self, "execution_tape", None), now, early_until)
                    if mark_resume:
                        self._boundary(now, "resumed", journal)
                        mark_resume = False
                    if pulse:
                        self._pulse(now, "ok", journal)
            except Exception as error:
                if interrupted is None:
                    # An append may have been processing a buffered observation.
                    # Include the entire admissible receipt jitter in its window.
                    interrupted = max(session.market_open, now - timedelta(seconds=30)) if session else now
                    self._boundary(interrupted, "gap", journal)
                hard = (not isinstance(error, OSError) or isinstance(error, PermissionError)
                        or error.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)))
                if not hard and attempts < len(RETRY):
                    wait = RETRY[attempts]
                    attempts += 1
                    LOG.warning("[auxiliary_gap] retry %d in %ds (%s)", attempts, wait, type(error).__name__)
                    self._pulse(now, "retrying", journal)
                    self.stop.wait(wait)
                else:
                    LOG.warning("[auxiliary_gap] suspended for this session (%s)", type(error).__name__)
                    self._pulse(now, "stopped", journal)
                    self._failed = now.date()
                    task = interrupted = None
                    self._channels = {}
                journal = None

    def _run(self, session, events):
        # The original method is frozen by the prospective finalist hash. Keep
        # this override identical except for the instrumented stream factory.
        # Recovery stays in the original writer. Its bounded queue, profile
        # cache and post-entry observer survive a transient writer failure.
        end = session.market_close + MAX_DELAY
        attempt, seen_drops = 0, 0
        while not self.stop.is_set() and datetime.now(EASTERN) < end:
            stream = None
            try:
                day = CaptureDay(self.data_dir, session, self.profiles)
                # Expose only the bounded, thread-safe buffer of already received depth.
                # The order owner never waits for the writer or subscribes to more names.
                self.execution_tape = day.alternatives
                stream = self._stream = _ObserverStream(self.config, day, events, self)
                if attempt:
                    boundary(self.data_dir, session, "resumed", datetime.now(EASTERN), "writer")
                    LOG.info("[shadow_recovered] writer resumed, attempt=%d watched=%d",
                             attempt, len(day.stream_roster()))
                self._beat = monotonic()
                while not self.stop.is_set() and (now := datetime.now(EASTERN)) < end:
                    clock = monotonic()
                    if self._stalled or clock - self._beat > HEARTBEAT_SECONDS:
                        boundary(self.data_dir, session, "gap", now - timedelta(seconds=clock-self._beat),
                                 "heartbeat")
                        boundary(self.data_dir, session, "resumed", now, "heartbeat")
                        LOG.warning("[shadow_gap] writer stalled for %.1fs and resumed", clock-self._beat)
                        self._stalled = False
                    self._beat = clock
                    if (self._dropped or stream.queue_full) and not seen_drops:
                        seen_drops = self._dropped + stream.queue_full
                        boundary(self.data_dir, session, "gap", now, "queue_full", seen_drops)
                    stream.update()
                    try:
                        item = events.get(timeout=.5)
                    except Empty:
                        continue
                    if len(item) == 2:
                        day.stream_sample(*item)
                    elif item[0] == "fallback":
                        day.fallback(*item[1:])
                    elif item[0] == "books":
                        day.books(*item[1:])
                    elif item[0] == "decision":
                        # Follow the first allocation chunks on the existing
                        # subscriptions. Only the in-memory depth buffer runs faster.
                        day.fast_until = item[1] + timedelta(minutes=2)
                        try:
                            day.alternatives.record(self.data_dir, *item[1:])
                        except (OSError, ArithmeticError, KeyError, TypeError, ValueError) as error:
                            # A diagnostic error cannot take down the full-session writer.
                            LOG.warning("[shadow_gap] alternative observation unavailable (%s)", type(error).__name__)
                            boundary(self.data_dir, session, "gap", now, "comparison")
                    else:
                        day.roster(*item)
                break
            except Exception as error:
                hard = (isinstance(error, (_StorageLimit, PermissionError, MemoryError))
                        or getattr(error, "errno", None) in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)))
                self._halted = hard or attempt >= len(WRITER_RETRIES)
                reason = type(error).__name__
                boundary(self.data_dir, session, "stopped" if self._halted else "gap", datetime.now(EASTERN), reason)
                if self._halted:
                    LOG.error("[shadow_gap] writer stopped for session (%s), attempts=%d", reason, attempt+1)
                    break
                wait = WRITER_RETRIES[attempt]
                attempt += 1
                LOG.warning("[shadow_gap] writer interrupted (%s), retry %d in %ds", reason, attempt, wait)
            finally:
                if stream is not None:
                    stream.close()
            self.stop.wait(wait)
        self._beat = None

    def close(self):
        super().close()
        if self._writer is not None and self._writer.is_alive():
            self._writer.join(timeout=2)
