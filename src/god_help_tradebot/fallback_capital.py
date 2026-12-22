"""Independent fallback budgets on observed executable depth. No broker or account access."""

from datetime import timedelta
from decimal import Decimal

from .borrow_evidence import availability
from .execution_evidence import fresh, observed_borrow, observed_quote, source_time
from .exits import FALLBACK_STOP, FALLBACK_TARGET, MAX_QUOTE_AGE_SECONDS, allocation_boundary
from .monitor import MonitorLoop
from .paper import WEBULL_DEPTH_BASIS
from .risk import OPENING_CHUNK_LIMIT, allocation_quantity, depth_chunk
from .shadow_sim import CONFIG, FEE, SLIP, _number


BUDGET = Decimal("100000")  # Same reference capital as the execution backtester.
ZERO = Decimal("0")


class BudgetPath:
    """One independent campaign per comparison. Orders can span multiple fresh books.

    Size requests from available capital, then simulate only observed fills at the
    opposing touch. No size rejection can be inferred from a small displayed book.
    Limit fills consume the target chunk first. After an exit starts, any remainder
    needs subsequent observed market depth. No fills can use the next session.
    """

    def __init__(self, sample):
        self.sample = sample
        self.sign = sample.sign
        self.entries = self.exits = self.chunks = self.exit_books = 0
        self.requested = self.first_requested = self.entry_books = 0
        self.spent = self.returned = ZERO
        self.sizes = set()
        self.target = self.stop = None
        self.target_size = 0
        self.last_book = self.last_receipt = self.previous = self.last_trade = None
        self.reason = self.triggered = self.allocation_halt = None
        self.gap = self.adding_done = False
        self.latest_locate = None

    def _borrow_lost(self):
        if not self.adding_done and not self.reason:
            # A lost locate does not tell us whether an outstanding market
            # order was canceled or filled. Do not score an inferred outcome.
            self.gap |= self.requested > self.entries
            self.adding_done = True
            self.allocation_halt = "borrow"

    def _entry(self, q, now):
        # The one-share path decides whether there was an admissible first book.
        if self.adding_done or now >= self.sample.session.exit_time:
            return
        short = self.sample.short
        if self.entries and short:
            # A dated profile or locate is not a permanent authorization.
            # Never add on a stale observation or after an explicit denial.
            locate = self.latest_locate or self.sample.locate
            if ((locate and observed_borrow(locate, now) is not True) or
                    (not locate and availability(self.sample.instrument, q.symbol, now) != "easy_to_borrow")):
                self._borrow_lost()
                return
        price = (q.bid if short else q.ask) * (1 + self.sign * SLIP)
        remaining = BUDGET - self.spent
        if self.requested == self.entries:
            # A setup change can veto a new order, but cannot cancel market
            # shares already in flight. Existing exit checks run before fills.
            if not all(CONFIG.accepts_price(float(x)) for x in (q.last, q.ask, q.bid)):
                return
            if self.sample.anchor_lost(q):
                self.adding_done = True
                return
            # Only a fully filled order permits a fresh request. This tape has
            # no broker rejection events, so it cannot justify a size reduction.
            request = min(OPENING_CHUNK_LIMIT, allocation_quantity(remaining, q.ask, remaining))
            while request in self.sizes:
                request -= 1
            if not request:
                self.adding_done = True
                return
            if not self.chunks:
                self.first_requested = request
            self.requested += request
            self.chunks += 1
        # A repeated displayed quantity can legitimately fill another part of
        # the same order. Never resize the outstanding request from that book.
        size = depth_chunk(self.requested - self.entries, q.bid_volume if short else q.ask_volume)
        if size * price > remaining:
            # A price jump can strand an outstanding order. We cannot infer a
            # smaller broker fill or its cancellation, so exclude this path.
            self.gap = True
            self.adding_done = True
            self.allocation_halt = "funding"
            return
        if not size:
            return
        # Equal partial fills are possible on the same market order. Like the
        # monitor, split subsequent protection around existing leg sizes.
        uncovered = size
        while uncovered:
            leg = uncovered
            while leg > 1 and leg in self.sizes:
                leg -= 1
            self.sizes.add(leg)
            uncovered -= leg
        self.entries += size
        self.entry_books += 1
        self.spent += size * price
        self.last_change = now
        if self.sample.policy != "close_only":
            target = MonitorLoop._leg_price(price * (1 + self.sign * self.sample.target_fraction), up=not short)
            stop = MonitorLoop._leg_price(price * (1 - self.sign * FALLBACK_STOP), up=not short)
            # Only the first reachable leg matters. Earlier fills retain their own brackets.
            if self.target is None or self.sign * (target - self.target) < 0:
                self.target, self.target_size = target, size
            elif target == self.target:
                self.target_size += size
            if self.stop is None or self.sign * (stop - self.stop) > 0:
                self.stop = stop

    def _guard(self, now, q, touch, crossed):
        if now >= self.sample.session.exit_time:
            return "closing_minute"
        if self.sample.policy == "close_only":
            return None
        trigger = touch if q.reference_price_basis == WEBULL_DEPTH_BASIS else q.last
        if self.sign * (trigger - self.stop) <= 0:
            return "stop"
        if self.sign * (crossed - self.target) >= 0:
            return "target"
        # A boundary can veto new slices before there is evidence of a fill.
        # Check the existing brackets before any research-only amendments.
        if not self.adding_done:
            self.allocation_halt = allocation_boundary(q, self.sample.short, (self.stop,), (self.target,))
            if self.allocation_halt:
                self.adding_done = True
        if self.sample.policy in ("bracket", "legacy_bracket"):
            return None
        basis = self.spent / self.entries
        gain = self.sign * (crossed - basis)
        if self.sample.policy == "stalled":
            if now - self.sample.entered >= timedelta(minutes=30) and gain <= 2 * FEE:
                return "stalled"
        elif gain >= basis * FALLBACK_TARGET / 2:
            raw = ((basis + self.sign * 2 * FEE) / (1 - self.sign * SLIP)
                   if self.sample.policy == "breakeven" else touch * (1 - self.sign * FALLBACK_STOP))
            stop = MonitorLoop._leg_price(raw, up=not self.sample.short)
            if self.sign * (stop - self.stop) > 0 and self.sign * (touch - stop) > 0:
                self.stop, self.last_change = stop, now
        return None

    def observe(self, event, *, _book=None):
        if not self.sample.entry or self.entries and self.exits == self.entries:
            return
        now, stamp = event["time"], source_time(event.get("asof"))
        if event["type"] == "borrow":
            if (self.sample.short and self.sample.entered <= now < self.sample.session.exit_time
                    and (not self.last_receipt or now >= self.last_receipt)
                    and observed_borrow(event, now) is not None):
                self.latest_locate = event
                if event["shortable"] is False:
                    self._borrow_lost()
            return
        if (not fresh(stamp, now, MAX_QUOTE_AGE_SECONDS)
                or not self.sample.start <= stamp <= now < self.sample.session.market_close
                or self.last_receipt and now < self.last_receipt
                or self.entries and stamp <= self.last_change
                or self.triggered and stamp < self.triggered):
            return
        self.last_receipt = now
        if event["type"] == "trade" and self.stop is not None and not self.reason:
            if (self.last_trade and stamp < self.last_trade or now >= self.sample.session.exit_time
                    or any(event.get(k, False) is not False for k in ("synthetic", "inferred"))):
                return
            price = _number(event.get("price"))
            if price and _number(event.get("volume")):
                self.last_trade = stamp
                if self.sign * (price - self.stop) <= 0:
                    self.reason, self.triggered = "stop", now
                elif not self.adding_done and self.sign * (price - self.target) >= 0:
                    # A standalone target print provides no exit liquidity.
                    self.adding_done, self.allocation_halt = True, "target"
            return
        if event["type"] != "quote" or self.last_book and stamp <= self.last_book:
            return
        q = _book if _book is not None else observed_quote(event, now)
        if not q:
            return
        self.last_book = stamp
        if self.previous:
            self.gap |= not fresh(self.previous, now, MAX_QUOTE_AGE_SECONDS)
        self.previous = now
        if self.entries == 0:
            self._entry(q, now)
            return
        touch = q.ask if self.sample.short else q.bid
        crossed = touch * (1 - self.sign * SLIP)
        if not self.reason:
            self.reason = self._guard(now, q, touch, crossed)
            if self.reason:
                self.triggered = now
        if not self.reason:
            self._entry(q, now)
            return
        remaining = self.entries - self.exits
        if self.reason == "target" and not self.exits:
            remaining, crossed = min(remaining, self.target_size), self.target
        size = depth_chunk(min(OPENING_CHUNK_LIMIT, remaining), q.ask_volume if self.sample.short else q.bid_volume)
        if size:
            self.returned += size * crossed
            self.exits += size
            self.exit_books += 1

    def result(self):
        row = dict(budget_usd=float(BUDGET), entry_shares=self.entries, exit_shares=self.exits,
                   first_requested_shares=self.first_requested, requested_shares=self.requested,
                   unfilled_shares=self.requested - self.entries, entry_chunks=self.chunks,
                   entry_books=self.entry_books, exit_books=self.exit_books, exit=self.reason,
                   allocation_halt=self.allocation_halt,
                   allocated_fraction=float(self.spent / BUDGET), path_gap=self.gap,
                   status="unresolved" if self.entries else "no_entry_book")
        if self.entries and self.entries == self.exits:
            gross = self.sign * (self.returned - self.spent)
            net = gross - 2 * FEE * self.entries
            row.update(status="closed", net_usd=float(net), net_per_dollar=float(net / BUDGET),
                       realized_target=gross >= self.spent * self.sample.target_fraction,
                       net_per_deployed_dollar=float(net / self.spent))
        return row
