"""Paper-only, sampled Webull QUOTE and TICK sidecars.

The trading loop only offers immutable discovery inputs to a bounded queue.
A separate writer owns the files, roster, and subscriptions. The feed has
its own sandbox market-data session and never receives a broker or ledger.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
import errno
import json
import logging
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
from threading import Event, Thread, get_ident
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

from .alternative_capture import AlternativeTape, boundary
from .autoscreen import discover_market_snapshots
from .broker import US_STOCK_CATEGORY, WEBULL_REGION, WEBULL_SANDBOX_ENDPOINT, WebullSessionConfig, is_rate_limit_error
from .borrow_evidence import ProfileReader
from .execution_evidence import executable, fresh, observed_borrow, source_time
from .fallback import FALLBACK_RULES, FallbackEngine, shadow_slots
from .historical_inputs import valid_symbol
from .orderflow import market_time
from .paper import Quote, WEBULL_DEPTH_BASIS
from .recorder import SessionRecorder
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session, opening_entry
from .screen import rank_opening_profiles, reach_ready
from .selection_signals import validate_reach

LOG = logging.getLogger("god_help_tradebot")
WATCH_LIMIT = 20
SAMPLE_SECONDS = 10
MAX_DELAY = timedelta(minutes=20)
DAY_LIMIT = 48 * 1024**2
TOTAL_LIMIT = 4 * 1024**3
FREE_FLOOR = 2 * 1024**3
WRITER_RETRIES = (2, 10, 30)
HEARTBEAT_SECONDS = 30


class _StorageLimit(OSError):
    """More writes would breach the observer's storage budget."""


def _ranked(main, snapshots, config):
    """Alternate sides within each tier. Preserve the original rank within that tier."""
    seen = set()
    controls = rank_opening_profiles(snapshots, config, require_reach=False)
    for selected, candidates in ((True, main), (False, controls)):
        sides = {"long": [], "short": []}
        joint = set()
        for rank, item in enumerate(candidates, 1):
            snap = item.candidate.snapshot
            side = "short" if item.profile in ("fade", "loser") else "long"
            if (not valid_symbol(snap.symbol) or len(snap.symbol) > 20 or (snap.symbol, side) in seen
                    or not selected and reach_ready(snap)):
                continue
            seen.add((snap.symbol, side))
            # Preserve original profile ranks. Separate distinct-symbol slots
            # let offline comparisons detect a missing nomination after dedup.
            joint_slot = 0 if snap.symbol in joint else len(joint) + 1
            joint.add(snap.symbol)
            sides[side].append(dict(symbol=snap.symbol, side=side, profile=item.profile, rank=rank,
                                    joint_slot=joint_slot, side_slot=len(sides[side]) + 1,
                                    main=selected, reach_ready=reach_ready(snap), score=item.candidate.score,
                                    snapshot=SessionRecorder._snapshot_to_dict(snap)))
        for pair in zip_longest(*sides.values()):
            for row in pair:
                if row is not None:
                    row.update(joint_size=len(joint), side_size=len(sides[row["side"]]))
                    yield row


class CaptureDay:
    """Single writer. Preserve the first view per symbol and direction across restarts."""

    def __init__(self, directory: Path, session, profiles=None):
        self.session = session
        self.profiles = profiles
        self.alternatives = AlternativeTape(session)
        self.fast_until = session.market_open + OPENING_WINDOW
        self.seen = set()
        self.watched = {}
        self.fallback_seen = {}
        self.fallback_watched = {}
        self.root = directory / "shadow"
        self.path = self.root / f"{session.session_date}.jsonl"
        self.delayed = self.root / "delayed" / self.path.name
        self.fallback_path = directory / "fallback" / self.path.name
        if any(p.is_symlink() for p in (self.root, self.root / "comparisons", self.root / "health",
                                        self.path, self.delayed.parent, self.delayed,
                                        self.fallback_path.parent, self.fallback_path)):
            raise ValueError("unsafe shadow archive")
        self.delayed.parent.mkdir(parents=True, exist_ok=True)
        self.fallback_path.parent.mkdir(parents=True, exist_ok=True)
        self.total = sum(p.stat().st_size for base in (self.root, self.delayed.parent, self.fallback_path.parent,
                                                       self.root / "comparisons", self.root / "health")
                         for p in base.glob("*.jsonl"))
        self.used = sum(p.stat().st_size for p in (self.path, self.delayed) if p.exists())
        self.fallback_used = self.fallback_path.stat().st_size if self.fallback_path.exists() else 0
        self._check_space()
        # A restart during an append may leave one partial record. Preserve it
        # and delimit the next write so that a malformed tail cannot eat it.
        for path in (self.path, self.delayed, self.fallback_path):
            if path.exists() and path.stat().st_size:
                with path.open("rb") as handle:
                    handle.seek(-1, 2)
                    if handle.read(1) != b"\n":
                        LOG.warning("[shadow_gap] partial append found on restart")
                        boundary(directory, session, "gap", datetime.now(EASTERN), "partial_append")
                        with path.open("ab") as out:
                            out.write(b"\n")
        if self.path.exists():
            with self.path.open("rb") as handle:
                for line in handle:
                    if b'"snapshot":' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        LOG.warning("[shadow_gap] skipped truncated roster line")
                        continue
                    symbol = row["symbol"]
                    stamp = market_time(row["time"])
                    if (row.get("promotion_eligible") is not False or stamp is None or not opening_entry(stamp)
                            or stamp.date() != session.session_date or row["side"] not in ("long", "short")
                            or not valid_symbol(symbol) or len(symbol) > 20 or symbol != row["snapshot"]["symbol"]):
                        raise ValueError("invalid shadow roster")
                    self.seen.add((symbol, row["side"]))
                    if row["watched"] is True:
                        self.watched.setdefault(symbol, stamp)
            if len(self.watched) > WATCH_LIMIT:
                raise ValueError("oversized shadow roster")
        if self.fallback_path.exists():
            with self.fallback_path.open("rb") as handle:
                for line in handle:
                    if b'"picks":' not in line:
                        continue
                    try:
                        row = json.loads(line)
                    except ValueError:
                        LOG.warning("[shadow_gap] truncated fallback roster")
                        continue
                    stamp = source_time(row["time"])
                    if (row.get("promotion_eligible") is not False or row.get("delayed") is not False
                            or row.get("rules") != FALLBACK_RULES or not stamp
                            or not fresh(source_time(row.get("observed_at")), stamp, 60)):
                        raise ValueError("invalid fallback roster")
                    for pick in shadow_slots(row["picks"], stamp, self.session, self.fallback_seen):
                        if pick.get("watched", True):
                            self.fallback_watched.setdefault(pick["symbol"], stamp)
            if len(self.fallback_watched) > WATCH_LIMIT:
                raise ValueError("oversized fallback roster")

    def _check_space(self):
        if shutil.disk_usage(self.root).free < FREE_FLOOR or self.total >= TOTAL_LIMIT or self.used >= DAY_LIMIT:
            raise _StorageLimit("shadow archive storage limit")
        self.next_check = self.total + 256 * 1024

    def _write(self, row, *, delayed=False, fallback=False):
        line = (json.dumps(dict(row, promotion_eligible=False, delayed=delayed),
                           separators=(",", ":"), allow_nan=False) + "\n").encode()
        if fallback:
            if self.fallback_used >= DAY_LIMIT:
                return
            self.fallback_used += len(line)
            if self.fallback_used >= DAY_LIMIT:
                LOG.warning("[shadow_gap] fallback archive day limit reached")
                boundary(self.root.parent, self.session, "stopped", datetime.now(EASTERN), "fallback_day_limit")
                return
        else:
            self.used += len(line)
        self.total += len(line)
        if self.used >= DAY_LIMIT or self.total >= min(self.next_check, TOTAL_LIMIT):
            self._check_space()
        path = self.fallback_path if fallback else self.delayed if delayed else self.path
        with path.open("ab") as out:
            out.write(line)

    def fallback(self, when, observed, picks, post_entry=False):
        if not fresh(observed, when, 60) or not self.session.market_open <= when < self.session.exit_time:
            return
        if not post_entry:
            self.fast_until = when + timedelta(seconds=120)
        roster = [dict(symbol=p.symbol, side=p.side, strategy=p.strategy, score=p.score,
                       evidence=p.evidence, signal_volume=p.snapshot.volume,
                       signal_price=p.snapshot.price, signal_high=p.snapshot.day_high, signal_low=p.snapshot.day_low,
                       scan_spread_pct=p.snapshot.spread_percent if p.snapshot.live_quote_available else None,
                       anchor=p.price_anchor() if p.strategy != "paradox" else None)
                  for p in picks if valid_symbol(p.symbol) and len(p.symbol) <= 20]
        selected = shadow_slots(roster, when, self.session, self.fallback_seen)
        if selected:
            # Retain the nomination even if no subscription slot is left.
            # Freeze allocation by roster order before observing any books.
            watched = set(self.fallback_watched)
            for pick in selected:
                pick["watched"] = pick["symbol"] in watched or len(watched) < WATCH_LIMIT
                if pick["watched"]:
                    watched.add(pick["symbol"])
            if self.profiles:
                facts = self.profiles.latest(when, [p["symbol"] for p in selected if p["side"] == "short"])
                for pick in selected:
                    if pick["side"] == "short" and pick["symbol"] in facts:
                        pick["short_evidence"] = facts[pick["symbol"]]
            self._write(dict(time=when.isoformat(), observed_at=observed.isoformat(), rules=FALLBACK_RULES,
                             picks=selected, source="webull_sandbox_scan", post_entry=post_entry), fallback=True)
            for pick in selected:
                if pick["watched"]:
                    self.fallback_watched.setdefault(pick["symbol"], when)

    def books(self, when, quotes, borrow):
        # The existing REST checks include the confirmation cohort, even for
        # names that did not reach the final order. Do not request more books.
        for quote in quotes:
            if quote and executable(quote, when):
                self.alternatives.add(_book(quote), when, "webull_sandbox_rest")
        if not self.fallback_watched or not self.session.market_open <= when < self.session.market_close:
            return
        books = [_book(q) for q in quotes if q.symbol in self.fallback_watched and executable(q, when)
                 and self.fallback_watched[q.symbol] <= q.asof]
        locates = {}
        for symbol, row in borrow.items():
            if symbol in self.fallback_watched and observed_borrow(row, when) is not None:
                locates[symbol] = {k: str(row[k]) if isinstance(row[k], datetime) else row[k]
                                   for k in ("shortable", "source", "asof", "available_at", "expires_at") if k in row}
        if books or locates:
            self._write(dict(time=when.isoformat(), source="webull_sandbox_rest", quotes=books, borrow=locates),
                        fallback=True)

    def stream_roster(self):
        return self.fallback_watched | self.watched

    def stream_sample(self, row, delayed):
        item = (row.get("quotes") or row["trades"])[0]
        symbol, stamp = item["symbol"], source_time(item["asof"])
        if symbol in self.watched and stamp >= self.watched[symbol]:
            self._write(row, delayed=delayed)
        if (not delayed and symbol in self.fallback_watched and stamp >= self.fallback_watched[symbol]
                and source_time(row["time"]) < self.session.market_close):
            self._write(row, fallback=True)

    def roster(self, when, observed, main, snapshots, config):
        if (not opening_entry(when) or when.date() != self.session.session_date
                or not timedelta(0) <= when - observed <= timedelta(seconds=60)):
            return
        previous = len(self.seen)
        for row in _ranked(main, snapshots, config):
            symbol = row["symbol"]
            key = symbol, row["side"]
            if key in self.seen:
                continue
            watched = symbol in self.watched or len(self.watched) < WATCH_LIMIT
            if self.profiles and row["side"] == "short":
                facts = self.profiles.latest(when, [symbol])
                if symbol in facts:
                    row["short_evidence"] = facts[symbol]
            try:
                self._write(dict(row, time=when.isoformat(), observed_at=observed.isoformat(), watched=watched))
            except (ValueError, TypeError):
                LOG.warning("[shadow_gap] invalid candidate snapshot")
                continue
            self.seen.add(key)
            if watched:
                self.watched.setdefault(symbol, when)
        if len(self.seen) != previous:
            LOG.info("[shadow_roster] candidates=%d watched=%d overflow=%d promotion_eligible=False",
                     len(self.seen), len(self.watched), sum(s not in self.watched for s, _ in self.seen))


def _book(quote):
    # Preserve decimal precision for replay's exact midpoint validation.
    book = SessionRecorder._quote_to_dict(quote)
    book.update(bid=str(quote.bid), ask=str(quote.ask), last=str(quote.last))
    return book


def _sample(topic, message, received, session, watched):
    """Keep source and receipt clocks. A missing last trade is never inferred from a book."""
    symbol = message.basic.symbol
    stamp = market_time(message.time if topic == "tick" else message.basic.timestamp)
    if (symbol not in watched or stamp is None or not watched[symbol] <= stamp < session.market_close
            or not timedelta(0) <= received - stamp <= MAX_DELAY):
        return None
    row = dict(time=received.isoformat(), source="webull_sandbox_stream", sampled=True)
    if topic == "tick":
        price, volume = Decimal(str(message.price)), Decimal(str(message.volume))
        if not all(v.is_finite() and v > 0 for v in (price, volume)):
            return None
        row["trades"] = [dict(symbol=symbol, asof=stamp.isoformat(), price=str(price), volume=str(volume))]
    elif topic == "quote":
        bid, ask = message.bids[0], message.asks[0]
        quote = Quote(symbol, bid.price, ask.price, (bid.price + ask.price) / 2,
                      Decimal(str(bid.size)), Decimal(str(ask.size)), asof=stamp,
                      reference_price_basis=WEBULL_DEPTH_BASIS)
        if not executable(quote, stamp):
            return None
        row["quotes"] = [_book(quote)]
    else:
        return None
    return row, received - stamp > timedelta(seconds=30)


def _new_client(config):
    from webull.data.data_streaming_client import DataStreamingClient
    from webull.data.internal.default_retry_policy import DefaultQuotesRetryPolicy

    return DataStreamingClient(config.api_key, config.api_secret, WEBULL_REGION, uuid4().hex,
                               http_host=WEBULL_SANDBOX_ENDPOINT, mqtt_host="data-api.sandbox.webull.com",
                               tls_enable=True, retry_policy=DefaultQuotesRetryPolicy(max_retry_times=2))


@contextmanager
def _quiet_sdk():
    """Webull may log signed request headers on errors. Suppress just this caller."""
    caller = get_ident()
    logger = logging.getLogger("webull.core.client")
    def other_threads(record):
        return record.thread != caller
    logger.addFilter(other_threads)
    try:
        yield
    finally:
        logger.removeFilter(other_threads)


class _Stream:
    """The SDK handles incoming messages on a daemon. The writer controls subscriptions."""

    def __init__(self, config, day, events):
        self.config, self.day, self.events = config, day, events
        self.ready = Event()
        self.acknowledged = Event()
        self.next_attempt = 0
        self.next_connect = 0
        self.subscribed = set()
        self.last = {}
        self.fast_quotes = {}
        self.client = self.worker = None
        self.dropped = 0
        self.queue_full = 0

    def _receive(self, client, topic, message):
        if topic not in ("quote", "tick") or client is not self.client:
            return
        try:
            received = datetime.now(EASTERN)
            key = topic, message.basic.symbol
            keep_sample = key not in self.last or (received - self.last[key]).total_seconds() >= SAMPLE_SECONDS
            # Use the already subscribed feed for the short decision intervals.
            # A bounded in-memory buffer leaves full-day logging at its normal rate.
            fast = (topic == "quote" and received < self.day.fast_until
                    and (key not in self.fast_quotes or (received - self.fast_quotes[key]).total_seconds() >= .1))
            if not keep_sample and not fast:
                return
            item = _sample(topic, message, received, self.day.session, self.day.stream_roster())
            if item and topic == "quote" and not item[1]:
                # Keep the normal sampled feed available for later chunks and
                # the closing window without new subscriptions or REST calls.
                self.day.alternatives.add(item[0]["quotes"][0], received, "webull_sandbox_stream")
                if fast:
                    self.fast_quotes[key] = received
            if item and keep_sample:
                self.events.put_nowait(item)
                self.last[key] = received
        except Full:
            self.queue_full += 1
            self.dropped += 1
        except (AttributeError, IndexError, InvalidOperation, TypeError, ValueError, OverflowError):
            self.dropped += 1

    def _listen(self):
        try:
            with _quiet_sdk():
                self.client.connect_and_loop_forever(logger_enable=False)
        except Exception as error:
            LOG.warning("[shadow_gap] stream stopped (%s)", type(error).__name__)

    def update(self):
        if monotonic() < self.next_attempt:
            return
        if not (self.day.watched or self.day.fallback_watched):
            # Connect before the opening decision. Subscriptions still require
            # a recorded roster. No quote from before the bell is admitted.
            if (not getattr(self.config, "api_key", None) or not getattr(self.config, "api_secret", None)
                    or not timedelta(0) < self.day.session.market_open - datetime.now(EASTERN) <= timedelta(seconds=30)):
                return
        try:
            if self.worker is None or not self.worker.is_alive():
                if monotonic() < self.next_connect:
                    return
                self.next_connect = monotonic() + 60
                self.ready.clear()
                self.client = _new_client(self.config)
                self.client.on_quotes_message = self._receive
                self.client.on_quotes_subscribe = lambda *_: self.ready.set()
                self.client.on_subscribe_success = lambda *_: self.acknowledged.set()
                self.worker = Thread(target=self._listen, daemon=True, name="shadow-feed")
                self.worker.start()
                self.next_attempt = monotonic() + 1
                return
            if self.ready.is_set():
                self.ready.clear()
                self.subscribed.clear()  # server drops subscriptions on disconnect
            if not self.client.is_connected():
                return
            # Give the original roster its own subscription even on reconnect.
            wanted = [s for s in self.day.watched if s not in self.subscribed]
            if not wanted:
                wanted = [s for s in self.day.fallback_watched if s not in self.subscribed]
            if wanted:
                self.acknowledged.clear()
                with _quiet_sdk():
                    self.client.subscribe(wanted, US_STOCK_CATEGORY, ["QUOTE", "TICK"])
                if not self.acknowledged.is_set():
                    raise RuntimeError("missing stream acknowledgement")
                self.subscribed.update(wanted)
                self.next_attempt = monotonic() + 5
                LOG.info("[shadow_feed] subscribed %d symbols via sandbox stream", len(wanted))
        except Exception as error:
            self.next_attempt = monotonic() + 60
            LOG.warning("[shadow_gap] subscription unavailable (%s)", type(error).__name__)

    def close(self):
        if self.client is not None:
            client, self.client = self.client, None  # discard callbacks from a retired connection
            try:
                client.disconnect()
            except Exception as error:
                LOG.warning("[shadow_gap] closing stream (%s)", type(error).__name__)
        if self.dropped:
            LOG.warning("[shadow_gap] dropped %d sample messages", self.dropped)


def _market_only(config):
    """A new sandbox data client. Never construct a trade client or request account data."""
    from webull.core.client import ApiClient
    from webull.data.data_client import DataClient

    api = ApiClient(config.api_key, config.api_secret, WEBULL_REGION)
    api.add_endpoint(WEBULL_REGION, WEBULL_SANDBOX_ENDPOINT)
    return SimpleNamespace(session=SimpleNamespace(data_client=DataClient(api)))


class _PostEntry:
    """Continue sampling the same screener after a confirmed trade, without consuming depth requests."""

    def __init__(self, config, session, events, stop, profiles=None):
        self.config, self.session, self.events, self.stop = config, session, events, stop
        self.profiles = profiles
        self.cutoff = min(session.exit_time, session.market_open + timedelta(minutes=95))
        self.seeds = {}
        self.worker = None

    def seed(self, when, snapshots):
        if not self.worker and self.session.market_open <= when < self.cutoff:
            # Retain the opening range and the rolling tape. MarketSnapshot is immutable.
            minute = (when - self.session.market_open) // timedelta(minutes=1)
            self.seeds[minute] = when, tuple(snapshots)
            for stale in [m for m in self.seeds if 15 <= m < minute - 15]:
                del self.seeds[stale]

    def start(self, when, strategy, writer):
        if (self.worker is not None or self.stop.is_set() or not writer.is_alive()
                or not strategy.allow_fallback or not self.session.market_open <= when < self.cutoff):
            return
        self.worker = Thread(target=self._run, args=(strategy, writer), name="shadow-scans", daemon=True)
        self.worker.start()

    def _run(self, strategy, writer):
        try:
            engine = FallbackEngine()
            ranges = {}
            next_scan = self.session.market_open + OPENING_WINDOW
            for observed, batch in sorted(self.seeds.values(), key=lambda item: item[0]):
                engine.observe(batch, observed)
                # The post-entry worker has no history fetches. Retain only the
                # prior-session scale already known to the same day's recorder.
                for snapshot in batch:
                    if snapshot.prior_session_range is not None:
                        try:
                            validate_reach(snapshot, observed)
                        except (ValueError, TypeError, OverflowError):
                            continue
                        ranges[snapshot.symbol] = dict(observed_at=observed.isoformat(),
                                                       prior_session_range=snapshot.prior_session_range)
                next_scan = max(next_scan, observed + timedelta(minutes=1))
            self.seeds.clear()
            feed, offset = None, 0
            while writer.is_alive() and not self.stop.is_set():
                start = datetime.now(EASTERN)
                if not self.session.market_open <= start < self.cutoff:
                    return
                if start < next_scan:
                    self.stop.wait((min(next_scan, self.cutoff) - start).total_seconds())
                    continue
                next_scan = start + timedelta(minutes=1)
                try:
                    with _quiet_sdk():
                        if feed is None:
                            feed = _market_only(self.config)
                        scan = discover_market_snapshots(feed, strategy, allow_shorts=strategy.allow_shorts,
                                                         now=start, quote_offset=offset, allow_price_fallback=True)
                    offset = scan.next_offset
                    received = datetime.now(EASTERN)
                    if received >= self.cutoff or self.stop.is_set() or not writer.is_alive():
                        return
                    if not fresh(start, received, 60):
                        next_scan = received + timedelta(minutes=1)
                        continue
                    engine.rank(scan.snapshots, received, strategy)
                    if self.profiles:
                        self.profiles.offer(received, [s.symbol for s in scan.snapshots])
                    if engine.shadow:
                        # Attach diagnostics to copies *after* the engine chooses
                        # and numbers the nominations. Original scores stay intact.
                        picks = tuple(replace(p, evidence=dict(p.evidence, seed_range=ranges[p.symbol]))
                                      if p.symbol in ranges else p for p in engine.shadow)
                        self.events.put_nowait(("fallback", received, start, picks, True))
                except Exception as error:
                    backoff = 5 if is_rate_limit_error(error) else 1
                    next_scan = datetime.now(EASTERN) + timedelta(minutes=backoff)
                    LOG.warning("[shadow_gap] research scan unavailable (%s), retry in %d min",
                                type(error).__name__, backoff)
        except Exception as error:
            LOG.warning("[shadow_gap] post-entry scans stopped (%s)", type(error).__name__)


class ShadowCapture:
    """Start one off-thread writer per regular session. No synchronous data requests."""

    def __init__(self, data_dir, config):
        if not config.sandbox_mode or config.live_mode:
            raise ValueError("paper capture requires a sandbox session")
        self.data_dir = Path(data_dir)
        self.config = WebullSessionConfig(api_key=config.api_key, api_secret=config.api_secret)
        self.day = None
        self.stop = Event()
        self.events = Queue(maxsize=512)
        self.survey = None
        self.profiles = None
        self._beat = None
        self._stalled = False
        self._dropped = 0
        self._halted = False

    def tick(self, when):
        local = when.astimezone(EASTERN)
        if self.stop.is_set():
            return
        if self.day == local.date():
            if (not self._halted and self._beat is not None and not self._stalled
                    and monotonic() - self._beat > HEARTBEAT_SECONDS):
                self._stalled = True
                LOG.warning("[shadow_gap] writer heartbeat overdue, no concurrent replacement")
            return
        session = get_trading_session(local.date())
        if session and session.market_open - timedelta(minutes=1) <= local < session.market_close + MAX_DELAY:
            self.day = local.date()
            self.events = Queue(maxsize=512)
            self._beat = monotonic()
            self._stalled = self._halted = False
            self._dropped = 0
            self.profiles = ProfileReader(self.config, session, self.stop)
            self.survey = _PostEntry(self.config, session, self.events, self.stop, self.profiles)
            self.writer = Thread(target=self._run, args=(session, self.events), daemon=True, name="shadow-writer")
            try:
                self.writer.start()
            except RuntimeError:
                self.day = None
                raise

    def _offer(self, item):
        """The order owner never touches storage, waits for the feed, or retries an offer."""
        if self.stop.is_set() or self._halted:
            return
        try:
            self.events.put_nowait(item)
        except Full:
            self._dropped += 1
            if self._dropped == 1:
                LOG.warning("[shadow_gap] observer queue full, monitoring continues")

    def decision(self, when, payload):
        """Offer a completed decision trace without account data or submission authority."""
        local = when.astimezone(EASTERN)
        if payload.get("entry") and self.day == local.date():
            self._offer(("decision", local, payload))

    def prefetch(self, when, snapshots):
        self.tick(when)
        if self.profiles and not self.stop.is_set():
            self.profiles.offer(when.astimezone(EASTERN), [s.symbol for s in snapshots])

    def short_evidence(self, when, symbols):
        return self.profiles.latest(when, symbols) if self.profiles else {}

    def seed(self, when, snapshots):
        """Carry the pre-entry observations across the handoff, never any account or order data."""
        self.prefetch(when, snapshots)
        if self.survey and not self.stop.is_set():
            self.survey.seed(when.astimezone(EASTERN), snapshots)

    def after_entry(self, when, config):
        """Called only after the sandbox runner confirms today's trade. Idempotent per session."""
        self.tick(when)
        if self.survey:
            self.survey.start(when.astimezone(EASTERN), config, self.writer)

    def observe(self, when, observed, main, snapshots, config):
        local = when.astimezone(EASTERN)
        if not opening_entry(local) or self.stop.is_set():
            return
        self.tick(local)
        self._offer((local, observed.astimezone(EASTERN), tuple(main), tuple(snapshots), config))

    def fallback(self, when, observed, picks):
        """Offer the complete set of strategy leaders before requesting execution books."""
        local = when.astimezone(EASTERN)
        if not picks or self.stop.is_set():
            return
        self.tick(local)
        if self.day == local.date():
            self._offer(("fallback", local, observed.astimezone(EASTERN), tuple(picks)))

    def books(self, when, quotes, *, borrow=None):
        """Offer observed REST books or explicit locate evidence, including after entry."""
        local = when.astimezone(EASTERN)
        if not self.stop.is_set() and self.day == local.date():
            self._offer(("books", local, tuple(quotes), dict(borrow or {})))

    def _run(self, session, events):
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
                stream = _Stream(self.config, day, events)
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
        self.stop.set()
