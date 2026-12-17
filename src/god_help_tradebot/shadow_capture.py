"""Paper-only, sampled Webull QUOTE and TICK sidecars.

The trading loop only offers immutable discovery inputs to a bounded queue.
A separate writer owns the files, roster, and subscriptions. The feed has
its own sandbox market-data session and never receives a broker or ledger.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import zip_longest
import json
import logging
from pathlib import Path
from queue import Empty, Full, Queue
import shutil
from threading import Event, Thread, get_ident
from time import monotonic
from uuid import uuid4

from .broker import US_STOCK_CATEGORY, WEBULL_REGION, WEBULL_SANDBOX_ENDPOINT, WebullSessionConfig
from .execution_evidence import executable
from .historical_inputs import valid_symbol
from .orderflow import market_time
from .paper import Quote, WEBULL_DEPTH_BASIS
from .recorder import SessionRecorder
from .schedule import EASTERN, get_trading_session, opening_entry
from .screen import rank_opening_profiles, reach_ready

LOG = logging.getLogger("god_help_tradebot")
WATCH_LIMIT = 20
SAMPLE_SECONDS = 10
MAX_DELAY = timedelta(minutes=20)
DAY_LIMIT = 48 * 1024**2
TOTAL_LIMIT = 4 * 1024**3
FREE_FLOOR = 2 * 1024**3


def _ranked(main, snapshots, config):
    """Alternate sides within each tier. Preserve the original rank within that tier."""
    seen = set()
    controls = rank_opening_profiles(snapshots, config, require_reach=False)
    for selected, candidates in ((True, main), (False, controls)):
        sides = {"long": [], "short": []}
        for rank, item in enumerate(candidates, 1):
            snap = item.candidate.snapshot
            side = "short" if item.profile in ("fade", "loser") else "long"
            if (not valid_symbol(snap.symbol) or len(snap.symbol) > 20 or (snap.symbol, side) in seen
                    or not selected and reach_ready(snap)):
                continue
            seen.add((snap.symbol, side))
            sides[side].append(dict(symbol=snap.symbol, side=side, profile=item.profile, rank=rank,
                                    main=selected, reach_ready=reach_ready(snap), score=item.candidate.score,
                                    snapshot=SessionRecorder._snapshot_to_dict(snap)))
        for pair in zip_longest(*sides.values()):
            yield from (row for row in pair if row is not None)


class CaptureDay:
    """Single writer. Preserve the first view per symbol and direction across restarts."""

    def __init__(self, directory: Path, session):
        self.session = session
        self.seen = set()
        self.watched = {}
        self.root = directory / "shadow"
        self.path = self.root / f"{session.session_date}.jsonl"
        self.delayed = self.root / "delayed" / self.path.name
        if any(p.is_symlink() for p in (self.root, self.path, self.delayed.parent, self.delayed)):
            raise ValueError("unsafe shadow archive")
        self.delayed.parent.mkdir(parents=True, exist_ok=True)
        self.total = sum(p.stat().st_size for base in (self.root, self.delayed.parent)
                         for p in base.glob("*.jsonl"))
        self.used = sum(p.stat().st_size for p in (self.path, self.delayed) if p.exists())
        self._check_space()
        # A restart during an append may leave one partial record. Preserve it
        # and delimit the next write so that a malformed tail cannot eat it.
        for path in (self.path, self.delayed):
            if path.exists() and path.stat().st_size:
                with path.open("rb") as handle:
                    handle.seek(-1, 2)
                    if handle.read(1) != b"\n":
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

    def _check_space(self):
        if shutil.disk_usage(self.root).free < FREE_FLOOR or self.total >= TOTAL_LIMIT or self.used >= DAY_LIMIT:
            raise OSError("shadow archive storage limit")
        self.next_check = self.used + 256 * 1024

    def _write(self, row, *, delayed=False):
        line = (json.dumps(dict(row, promotion_eligible=False, delayed=delayed),
                           separators=(",", ":"), allow_nan=False) + "\n").encode()
        self.used += len(line)
        self.total += len(line)
        if self.used >= min(self.next_check, DAY_LIMIT) or self.total >= TOTAL_LIMIT:
            self._check_space()
        path = self.delayed if delayed else self.path
        with path.open("ab") as out:
            out.write(line)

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
        book = SessionRecorder._quote_to_dict(quote)
        # Preserve decimal precision for replay's exact midpoint validation.
        book.update(bid=str(quote.bid), ask=str(quote.ask), last=str(quote.last))
        row["quotes"] = [book]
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
        self.client = self.worker = None
        self.dropped = 0

    def _receive(self, client, topic, message):
        if topic not in ("quote", "tick") or client is not self.client:
            return
        try:
            received = datetime.now(EASTERN)
            key = topic, message.basic.symbol
            if key in self.last and (received - self.last[key]).total_seconds() < SAMPLE_SECONDS:
                return
            item = _sample(topic, message, received, self.day.session, self.day.watched)
            if item:
                self.events.put_nowait(item)
                self.last[key] = received
        except (AttributeError, IndexError, InvalidOperation, TypeError, ValueError, OverflowError, Full):
            self.dropped += 1

    def _listen(self):
        try:
            with _quiet_sdk():
                self.client.connect_and_loop_forever(logger_enable=False)
        except Exception as error:
            LOG.warning("[shadow_gap] stream stopped (%s)", type(error).__name__)

    def update(self):
        if not self.day.watched or monotonic() < self.next_attempt:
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
            wanted = [s for s in self.day.watched if s not in self.subscribed]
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
            try:
                self.client.disconnect()
            except Exception as error:
                LOG.warning("[shadow_gap] closing stream (%s)", type(error).__name__)
        if self.dropped:
            LOG.warning("[shadow_gap] dropped %d sample messages", self.dropped)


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

    def tick(self, when):
        local = when.astimezone(EASTERN)
        if self.day == local.date() or self.stop.is_set():
            return
        session = get_trading_session(local.date())
        if session and session.market_open - timedelta(minutes=1) <= local < session.market_close + MAX_DELAY:
            self.day = local.date()
            self.events = Queue(maxsize=512)
            Thread(target=self._run, args=(session, self.events), daemon=True, name="shadow-writer").start()

    def observe(self, when, observed, main, snapshots, config):
        local = when.astimezone(EASTERN)
        if not opening_entry(local) or self.stop.is_set():
            return
        self.tick(local)
        self.events.put_nowait((local, observed.astimezone(EASTERN), tuple(main), tuple(snapshots), config))

    def _run(self, session, events):
        stream = None
        try:
            day = CaptureDay(self.data_dir, session)
            stream = _Stream(self.config, day, events)
            while not self.stop.is_set() and datetime.now(EASTERN) < session.market_close + MAX_DELAY:
                stream.update()
                try:
                    item = events.get(timeout=.5)
                except Empty:
                    continue
                if len(item) == 2:
                    day._write(item[0], delayed=item[1])
                else:
                    day.roster(*item)
        except Exception as error:
            LOG.warning("[shadow_gap] writer stopped (%s)", type(error).__name__)
        finally:
            if stream is not None:
                stream.close()

    def close(self):
        self.stop.set()
