"""Matched, observation-only bracket comparisons. No orders, scoring or promotion hooks.

Keep acquisition prices and times identical in both arms. Only the anchoring
of the boundaries changes. Resting legs use only marketable displayed depth.
The next distinct book can begin liquidation of the remainder.
"""
from __future__ import annotations

from collections import Counter
from datetime import timedelta
from decimal import Decimal
from statistics import mean

from .execution_evidence import executable
from .exits import BRACKET_RULES, MAX_QUOTE_AGE_SECONDS, exit_fractions
from .schedule import EASTERN, get_trading_session

RULES = BRACKET_RULES + "/paired-average-v3"
GAP = timedelta(seconds=MAX_QUOTE_AGE_SECONDS)


class _Arm:
    def __init__(self):
        self.stop = self.target = self.trigger = self.at = self.closed = None
        self.sold = self.resting_fill = 0
        self.proceeds = Decimal(0)

    def crossings(self, trial, quote, price):
        mark = quote.last if quote.reference_price_basis == "observed_trade" else (
            quote.ask if trial.short else quote.bid)
        stop = mark >= self.stop if trial.short else mark <= self.stop
        target = price <= self.target if trial.short else price >= self.target
        return mark, stop, target

    def observe(self, trial, when, quote, price, depth):
        if self.closed:
            return
        remaining = eligible = trial.shares - self.sold
        resting = False
        if not self.trigger:
            if when >= trial.session.exit_time:
                if quote.asof < trial.session.exit_time:
                    return
                # The scheduled market exit was knowable before this book.
                self.trigger, self.at = "closing_minute", trial.session.exit_time
            else:
                # Match PaperBroker._fill_price: genuine prints trigger stops,
                # depth-only quotes use the executable side. Limits must cross
                # even after slippage. No assumed priority on conflicting hits.
                mark, stop, target = self.crossings(trial, quote, price)
                if not stop and not target:
                    return
                if stop and target:
                    trial.reason = "ambiguous_trigger"
                    return
                self.trigger, self.at = "stop" if stop else "target", when
                resting = True
                if self is trial.chunks:
                    if stop:
                        eligible = sum(n for s, _, n in trial.legs if (mark >= s if trial.short else mark <= s))
                    else:
                        eligible = sum(n for _, t, n in trial.legs if (price <= t if trial.short else price >= t))
        elif quote.asof <= self.at:
            return
        quantity = min(depth, eligible, max(1, int(eligible * trial.stress.partial_fraction)))
        if resting:
            self.resting_fill = quantity
        self.sold += quantity
        self.proceeds += price * quantity
        if self.sold == trial.shares:
            self.closed = when

    def result(self, trial):
        result = dict(stop=str(self.stop) if self.stop is not None else None,
                      target=str(self.target) if self.target is not None else None, trigger=self.trigger,
                      trigger_at=self.at.isoformat() if self.at else None, exit_shares=self.sold,
                      resting_fill=self.resting_fill)
        if self.closed:
            gross = (self.proceeds - trial.cost) * (-1 if trial.short else 1)
            fees = 2 * trial.shares * Decimal(str(trial.stress.fee_per_share))
            result.update(closed_at=self.closed.isoformat(), gross_pct=float(100 * gross / trial.cost),
                          net_pct=float(100 * (gross - fees) / trial.cost),
                          gross_target_met=gross >= trial.target * trial.cost)
        return result


class _Trial:
    """One independent unit per session, never one observation per chunk or quote."""
    def __init__(self, when, symbol, side, tier, config, stress):
        self.opened = self.last_fill = self.last_receipt = self.last_stamp = when
        self.session = get_trading_session(when.astimezone(EASTERN).date())
        self.symbol, self.side, self.tier = symbol, side, tier
        self.short = side == "short"
        self.stop, self.target = exit_fractions(config, tier == "fallback")
        self.stress = stress
        self.slip = Decimal(str(stress.slippage_bps)) / 10000
        self.chunks, self.position = _Arm(), _Arm()
        self.legs = []
        self.cost = Decimal(0)
        self.fills = self.shares = self.books = 0
        self.reason = self.last_book = None
        self.last_by_source, self.recent_books = {}, {}
        self.late_non_crossing = 0

    @property
    def closed(self):
        if self.chunks.closed and self.position.closed:
            return max(self.chunks.closed, self.position.closed)
        return None

    def fill(self, when, quantity, price):
        from .monitor import MonitorLoop
        if self.reason:
            return
        if (not self.session or not self.session.market_open <= when < self.session.exit_time
                or when < self.last_receipt or when < self.last_fill or quantity <= 0
                or not price.is_finite() or price <= 0):
            self.reason = "invalid_fill"
            return
        if self.chunks.trigger or self.position.trigger:
            self.reason = "entry_after_trigger"
            return
        self.last_fill = when
        self.cost += price * quantity
        self.shares += quantity
        self.fills += 1
        for arm, basis in ((self.chunks, price), (self.position, self.cost / self.shares)):
            stop = MonitorLoop._leg_price(basis * (1 + self.stop if self.short else 1 - self.stop), up=not self.short)
            target = MonitorLoop._leg_price(basis * (1 - self.target if self.short else 1 + self.target), up=not self.short)
            # The nearest individual leg on each side can liquidate all residual shares.
            if arm is self.chunks:
                self.legs.append((stop, target, quantity))
            if arm is self.chunks and self.fills > 1:
                stop = (min if self.short else max)(stop, arm.stop)
                target = (max if self.short else min)(target, arm.target)
            arm.stop, arm.target = stop, target

    def observe(self, when, quote, *, source=None):
        if self.reason or quote.symbol != self.symbol or not executable(quote, when):
            return
        if not self.session.market_open <= when < self.session.market_close or quote.asof <= self.last_fill:
            return
        price = quote.ask * (1 + self.slip) if self.short else quote.bid * (1 - self.slip)
        if source is not None:
            # Independent recorders see the same market at different delays.
            # Keep receipt order, deduplicate identical observations and reject
            # conflicting ones even if a newer quote has already arrived.
            if when < self.last_receipt or quote.asof < self.last_by_source.get(source, self.opened):
                self.reason = "out_of_order"
                return
            self.last_by_source[source] = quote.asof
            self.recent_books = {t: q for t, q in self.recent_books.items() if when - t <= GAP}
            if quote.asof in self.recent_books:
                if self.recent_books[quote.asof] != quote:
                    self.reason = "conflicting_books"
                return
            self.recent_books[quote.asof] = quote
            if (quote.asof < self.last_stamp and when < self.session.exit_time
                    and all(not arm.trigger and not any(arm.crossings(self, quote, price)[1:])
                            for arm in (self.chunks, self.position))):
                # Never use an older cross-feed observation to trigger, fill,
                # refresh a book, or bridge a missing interval. If either arm
                # could have acted, the usual out-of-order exclusion applies.
                self.late_non_crossing += 1
                return
        if quote.asof == self.last_stamp:
            if quote != self.last_book:
                self.reason = "conflicting_books"
            return
        if self.closed:
            return
        if when < self.last_receipt or quote.asof < self.last_stamp:
            self.reason = "out_of_order"
            return
        if when - self.last_receipt > GAP or quote.asof - self.last_stamp > GAP:
            self.reason = "book_gap"
            return
        self.last_receipt, self.last_stamp, self.last_book = when, quote.asof, quote
        self.books += 1
        depth = int(quote.ask_volume if self.short else quote.bid_volume)
        for arm in (self.chunks, self.position):
            arm.observe(self, when, quote, price, depth)

    def result(self):
        reason = self.reason or (None if self.closed else "incomplete_exit" if (
            self.position.trigger and self.chunks.trigger) else "incomplete_path")
        chunks, position = self.chunks.result(self), self.position.result(self)
        # Identical brackets (including single-fill controls) contain no evidence
        # about the effect of changing the anchor.
        diverged = (self.chunks.stop, self.chunks.target) != (self.position.stop, self.position.target)
        paired = not reason and diverged
        return dict(day=self.opened.astimezone(EASTERN).date().isoformat(), symbol=self.symbol, side=self.side,
                    tier=self.tier, fills=self.fills, shares=self.shares, books=self.books,
                    late_non_crossing=self.late_non_crossing,
                    basis=str(self.cost / self.shares) if self.shares else None,
                    chunk=chunks, position=position, paired=paired, reason=reason, promotion_eligible=False,
                    delta_pp=position["net_pct"] - chunks["net_pct"] if paired else None)


def _summary(rows):
    pairs = [r for r in rows if r["paired"]]
    estimates = {}
    for key in ("chunk", "position"):
        estimates[key] = dict(triggers=dict(Counter(r[key]["trigger"] for r in pairs)),
                              gross_targets=sum(r[key]["gross_target_met"] for r in pairs),
                              net_wins=sum(r[key]["net_pct"] > 0 for r in pairs),
                              mean_net_pct=mean(r[key]["net_pct"] for r in pairs) if pairs else None)
    return dict(observed=len(rows), paired=len(pairs), censored=dict(Counter(r["reason"] for r in rows if r["reason"])),
                identical=sum(not r["reason"] and not r["paired"] for r in rows),
                mean_delta_pp=mean(r["delta_pp"] for r in pairs) if pairs else None, **estimates)


def _report(rows, source, stress):
    groups = {tier + "_" + side: _summary([r for r in rows if (r["tier"], r["side"]) == (tier, side)])
              for tier in ("main", "fallback") for side in ("long", "short")}
    return dict(rules=RULES, source=source, promotion_eligible=False, by_tier=groups, sessions=len(rows),
                pairs=sum(r["paired"] for r in rows), recent=sorted(rows, key=lambda r: r["day"])[-20:],
                exit_slippage_bps=stress.slippage_bps, fee_per_share_per_leg=stress.fee_per_share,
                method="Same priced entries, first individual boundary vs current weighted average. "
                       "Stops use trade print or depth-only executable side. Marketable resting legs can fill at "
                       "the trigger after slippage. Liquidate residual shares from the next fresh book or time "
                       "exits from the closing minute, subject to "
                       "displayed depth. Hypothetical estimates exclude queueing and bracket replacements. "
                       "Pairs require distinct brackets and complete paths. Delta is position minus chunk net return "
                       "in percentage points. Samples can miss touches. Sources may overlap.")


class Comparison:
    """Read-only listener for priced replay entries and independently clocked exit books."""
    def __init__(self, config, stress):
        self.config, self.stress, self.trials = config, stress, {}
        self.interrupted, self.outage = set(), False

    def fill(self, when, symbol, side, tier, quantity, price):
        day = when.astimezone(EASTERN).date().isoformat()
        if day not in self.trials:
            self.trials[day] = _Trial(when, symbol, side, tier, self.config, self.stress)
        trial = self.trials[day]
        if (trial.symbol, trial.side, trial.tier) != (symbol, side, tier):
            trial.reason = "mixed_campaigns"
        if self.outage or symbol in self.interrupted:
            trial.reason = "interrupted"
        trial.fill(when, quantity, price)

    def check_step(self, when, step, outage):
        self.outage = outage
        self.interrupted = {s for k in ("halted", "volatility_pauses", "provider_gaps") for s in step.get(k, ())}
        self.interrupted.update(a.get("symbol") for a in step.get("corporate_actions", ()))
        trial = self.trials.get(when.astimezone(EASTERN).date().isoformat())
        if trial and not trial.closed and not trial.reason and (outage or trial.symbol in self.interrupted):
            trial.reason = "interrupted"

    def observe(self, when, quote, raw):
        delayed = raw.get("delayed", False) is not False or raw.get("delay_minutes")
        if delayed:
            self.interrupted.add(quote.symbol)
        if not self.trials:
            return
        trial = self.trials.get(when.astimezone(EASTERN).date().isoformat())
        if trial and quote.symbol == trial.symbol:
            if delayed:
                if not trial.closed:
                    trial.reason = "delayed_book"
                return
            trial.observe(when, quote)

    def report(self, allocations=None):
        for day, trial in self.trials.items():
            if (allocations or {}).get(day, {}).get("truncated"):
                trial.reason = "truncated_entries"
        return _report([trial.result() for trial in self.trials.values()], "execution_replay", self.stress)

def _receipts(path, days):
    """Recover the increments actually known at each receipt, not the final VWAP backdated to first fill."""
    from collections import defaultdict
    import json
    from .adaptive_coverage import _signature
    from .validation_health import _observed, _stamp

    before = _signature(path)
    orders, gaps = _observed(path, days)
    receipts = defaultdict(list)
    if not orders:
        return receipts, gaps
    last = {}
    with path.open("rb") as tape:
        if before[0] > 8 * 1024**2:
            tape.seek(before[0] - 8 * 1024**2)
            tape.readline(65536)
        for raw in tape:
            row = json.loads(raw)
            when = _stamp(row["at"])
            day = when.date().isoformat()
            qty = row.get("filled_quantity", 0)
            if day not in orders or day in gaps or not qty:
                continue
            key = day, row["client_order_id"]
            prior, cost = last.get(key, (0, Decimal(0)))
            amount = Decimal(str(row["fill_price"])) * qty
            if (not raw.endswith(b"\n") or type(qty) is not int or qty < prior or not amount.is_finite()
                    or (qty == prior and cost != amount) or (qty > prior and amount <= cost)):
                gaps.add(day)
                continue
            if qty > prior:
                receipts[day].append((when, row["role"], row["symbol"], row["side"], qty - prior, amount - cost))
            last[key] = qty, amount
    if before != _signature(path):
        raise ValueError("changed journal")
    for day, entries in orders.items():
        if any(e["event"] not in ("filled", "canceled", "rejected") for e in entries):
            gaps.add(day)
        for row in entries:
            if row.get("filled_quantity"):
                if row["fallback"] != (days[day]["tier"] == "fallback"):
                    gaps.add(day)
    return receipts, gaps


class _OverlappingReceipts(ValueError):
    """A later entry receipt arrived after liquidation was already observed."""


def _entries(campaign, receipts):
    """Match the entire known-size campaign, including closing receipts. Never infer a missing chunk."""
    from .execution_evidence import source_time
    short = campaign["side"] == "short"
    cost = proceeds = Decimal(0)
    shares = sold = 0
    entries = []
    for when, role, symbol, side, qty, amount in receipts:
        if symbol != campaign["symbol"] or when > source_time(campaign["closed_at"]):
            return []
        if role == "ENTRY" and side == ("SHORT" if short else "BUY"):
            if sold:
                raise _OverlappingReceipts
            shares += qty
            cost += amount
            entries.append((when, qty, amount / qty))
        elif role in ("PROTECTION", "EXIT") and side == ("BUY" if short else "SELL"):
            sold += qty
            proceeds += amount
        else:
            return []
    if not shares or sold != shares or entries[0][0] != source_time(campaign["opened_at"]):
        return []
    gross = float(100 * (proceeds / cost - 1) * (-1 if short else 1))
    return entries if abs(gross - campaign["realized_pct"]) < 1e-6 else []


def _paper_day(root, data, trial, campaign, entries, deadline):
    from heapq import merge
    from .adaptive_coverage import _events, _signature
    from .capture_audit import Delivery, scoped_gaps
    from .capture_health import gap_path
    from .execution_evidence import observed_quote
    from .locked_validation import digest
    from .research import read_json, write_json
    session, symbol = trial.session, trial.symbol
    day = session.session_date.isoformat()
    files = {name: data / folder / (day + ".jsonl") for name, folder in (
        ("primary", "."), ("main", "shadow"), ("fallback", "fallback"), ("learning", "learning"))}
    paths = [*files.values(), gap_path(data, day), data / "learning" / "health" / (day + ".jsonl")]
    before = [_signature(p) for p in paths]
    cache = root / "shadow" / "bracket-research" / (day + ".json")
    key = digest([RULES, campaign, [(t.isoformat(), n, str(p)) for t, n, p in entries], before,
                  str(trial.stress), str(trial.stop), str(trial.target), session.exit_time.isoformat()])
    stat = _signature(cache)
    if stat and stat[0] < 65536:
        try:
            saved = read_json(cache)
            if saved["key"] == key and saved["digest"] == digest([key, saved["row"]]):
                return saved["row"]
        except (ValueError, KeyError, TypeError, RecursionError):
            pass
    cutoffs = scoped_gaps(data, session)
    if cutoffs is None:
        trial.reason = "recorder_gap"
        return trial.result()
    candidate = dict(time=campaign["opened_at"], symbol=symbol)
    audit = Delivery({(trial.side, symbol): candidate}, session, cutoffs)
    counts = Counter()
    streams = [_events(name, path, {symbol}, session, deadline, counts, None, audit) for name, path in files.items()]
    cursor = 0
    for when, _, _, source, item in merge(*streams, key=lambda t: t[:2]):
        if trial.reason or (trial.closed and when > trial.closed + GAP):
            break
        while cursor < len(entries) and entries[cursor][0] <= when:
            trial.fill(*entries[cursor])
            cursor += 1
        if cursor and item["type"] == "quote":
            trial.observe(when, observed_quote(item, when), source=source)
    for entry in entries[cursor:]:
        trial.fill(*entry)
    reason = audit.reason(candidate, dict(exit_time=trial.closed))
    trial.reason = reason or trial.reason
    row = dict(trial.result(), paper_gross_pct=campaign["realized_pct"], paper_trigger=campaign.get("trigger"),
               paper_path_partial=campaign.get("partial"))
    if before != [_signature(p) for p in paths]:
        raise ValueError("changed tape")
    if cache.with_suffix(".json.tmp").is_symlink():
        raise ValueError("unsafe cache")
    write_json(cache, dict(key=key, row=row, digest=digest([key, row])), compact=True)
    return row


def shadow(root, data, now, campaigns, *, deadline=float("inf")):
    """Append-free reconstruction from actual paper receipts plus captured books after the real trade ends."""
    from datetime import date
    from time import monotonic
    from .adaptive_coverage import ERRORS
    from .backtest import ExecutionStress
    from .config import BotConfig, regular_session_strategy
    from .execution_evidence import source_time
    config, stress = regular_session_strategy(BotConfig()), ExecutionStress()
    rows, pending = [], []
    days = {}
    for day, campaign in campaigns.items():
        session = get_trading_session(date.fromisoformat(day))
        if session and now >= session.market_close + timedelta(minutes=20):
            days[day] = campaign
        else:
            pending.append(day)
    if days and monotonic() < deadline:
        try:
            receipts, gaps = _receipts(data.parent / "equity_performance.orders.log", days)
        except ERRORS:
            receipts, gaps = {}, set(days)
        for day in sorted(days, reverse=True):
            if monotonic() >= deadline:
                pending.append(day)
                continue
            campaign = days[day]
            trial = _Trial(source_time(campaign["opened_at"]), campaign["symbol"], campaign["side"], campaign["tier"],
                           config, stress)
            try:
                entries = _entries(campaign, receipts.get(day, [])) if day not in gaps else []
                if entries:
                    rows.append(_paper_day(root, data, trial, campaign, entries, deadline))
                    continue
                trial.reason = "unverified_receipts"
            except _OverlappingReceipts:
                trial.reason = "entry_receipt_after_exit_receipt"
            except TimeoutError:
                pending.append(day)
                continue
            except ERRORS:
                trial.reason = "invalid_tape"
            rows.append(trial.result())
    else:
        pending.extend(days)
    return dict(_report(rows, "paper_shadow", stress), pending_days=sorted(pending),
                status="processing" if pending else "audited" if rows else "waiting_for_campaigns")
