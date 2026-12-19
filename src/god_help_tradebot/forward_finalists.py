"""One fixed, prospective opening comparison. No broker, account or promotion access."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from math import isfinite
from statistics import mean

from .borrow_evidence import availability
from .execution_evidence import entry_report_known, fresh, observed_borrow, observed_quote, source_time
from .finalist_models import activity_discount
from .float_evidence import ShareEvidence
from .schedule import EASTERN, OPENING_WINDOW
from .shadow_sim import CONFIG, Path, gave_back

WAIT = timedelta(seconds=15)
DEPTHS = (1, 3, 5, 10, 20, None)
GROUPS = ("joint", "long", "short")
RISK = CONFIG.stop_pct * 100
OBJECTIVE = CONFIG.target_pct * 100
REPLAY_ERRORS = (OSError, ArithmeticError, ValueError, TypeError, KeyError, AttributeError)


def invalid():
    return dict(status="invalid", discovery={}, finalists=[], promotion_eligible=False)


def _known(row):
    return (isinstance(row, dict) and not row.get("delay_minutes", 0)
            and all(row.get(k, False) is False for k in ("synthetic", "inferred", "delayed")))


def _first(roster, group, main):
    # Main and reach-gate controls have separate ordinal scales. Never splice
    # candidates arriving in the next scan into a partially populated slate.
    rows = [r for r in roster if (group == "joint" or r["side"] == group)
            and (main is None or r.get("main") is main)]
    if not rows:
        return []
    stamp = min(source_time(r["time"]) for r in rows)
    rows = [r for r in rows if source_time(r["time"]) == stamp]
    if (any(type(r.get("rank")) is not int or r["rank"] < 1 or type(r.get("main")) is not bool
            or r["main"] != r.get("reach_ready") for r in rows)
            or len({(r["main"], r["rank"]) for r in rows}) != len(rows)):
        return None
    # Historical profile ranks can legitimately skip integers. New captures
    # include contiguous side and joint slots before the watchlist budget.
    scope = "joint" if group == "joint" else "side"
    slot, size = scope + "_slot", scope + "_size"
    result = {}
    for row in sorted(rows, key=lambda r: (not r["main"], r["rank"])):
        result.setdefault(row["symbol"], row)
    for tier in {r["main"] for r in rows}:
        picks = [r for r in result.values() if r["main"] is tier]
        if any(slot in r or size in r for r in picks):
            if any(type(r.get(slot)) is not int or r[slot] != i
                   or type(r.get(size)) is not int or r[size] != len(picks)
                   for i, r in enumerate(picks, 1)):
                return None
        elif tier and not any(r.get("main") is True and source_time(r["time"]) == stamp
                              and r.get("rank") == 1 for r in roster):
            return None
    return list(result.values())


def _center(change, scale):
    return .5 + .5 * change / (abs(change) + scale)


def _features(row, books, interest, borrow):
    """Fixed proxies at the deadline. Prices beyond that instant never enter here."""
    snap, f = row["snapshot"], row["features"]
    price, low, high = (float(snap[k]) for k in ("price", "day_low", "day_high"))
    side = row["side"]
    short = side == "short"
    sign = -1 if short else 1
    last = books[-1] if books else None
    mark = float(last.bid if short else last.ask) if last else price
    low, high = min(low, mark), max(high, mark)
    spread = pressure = withdrawal = bounce = squeeze = None
    if last:
        spread = float(200 * (last.ask - last.bid) / (last.ask + last.bid))
        support = last.ask_volume if short else last.bid_volume
        pressure = float(support / (last.ask_volume + last.bid_volume))
    if len(books) >= 2:
        prev = books[-2]
        withdrawal = (last.bid < prev.bid and last.bid_volume < prev.bid_volume
                      and last.ask - last.bid >= prev.ask - prev.bid)
        if interest is not None:
            squeeze = (interest >= .1 and last.bid > max(q.bid for q in books[:-1])
                       and last.bid_volume > prev.bid_volume)
    if len(books) >= 3:
        bounce = max(q.bid for q in books[1:-1]) > books[0].bid > last.bid

    # Spend only the directional extension already visible at the signal.
    # A prior day's typical gross range is not a predicted return.
    prior, pre = f.get("prior_session_range"), f.get("premarket_range")
    remaining = None
    if prior is not None and pre is not None:
        spent = ((high - mark) if short else (mark - low)) * 100 / mark
        room = max(0., min(prior, pre) - spent) * activity_discount(f.get("matched_volume"))
        remaining = room / (room + OBJECTIVE)
    safety = None
    if last:
        adverse = ((mark - low) if short else (high - mark)) * 100 / mark
        safety = RISK / (RISK + adverse + spread + .04 + 1 / mark)
        if short:
            if borrow not in ("easy_to_borrow", "confirmed"):
                safety = None
            elif squeeze:
                safety *= .5
    persistence = None
    if len(books) >= 2:
        move = sign * float(last.bid / books[0].bid - 1) * 100
        persistence = mean((_center(move, RISK), pressure))
    retention = None
    if last and high > low:
        location = ((high - mark) if short else (mark - low)) / (high - low)
        retention = mean((location, _center(sign * (mark / price - 1) * 100, RISK)))
    return dict(remaining=remaining, safety=safety, persistence=persistence, retention=retention,
                decision_borrow=borrow, short_interest=interest, squeeze=squeeze, failed_bounce=bounce,
                bid_withdrawal=withdrawal, decision_books=len(books), spread_percent=spread)


def _bearish(row):
    # No imputation of short permission or squeeze evidence. Leaders need a
    # dated locate, a measured setup and absence of active squeeze pressure.
    return (row["decision_borrow"] not in ("confirmed", "easy_to_borrow"),
            row.get("squeeze") is True, -sum(row.get(k) is True for k in ("failed_bounce", "bid_withdrawal")),
            row.get("squeeze") is None, not row["main"], row["rank"])


def _label(result, reason):
    if not reason:
        if result["status"] != "closed":
            reason = result["status"]
        elif result["path_gap"]:
            reason = "path_gap"
        elif result["borrow"] not in ("confirmed", "not_required"):
            reason = "borrow_" + result["borrow"]
    if reason:
        return dict(outcome="unmeasured", attrition=reason, net_return=None, gave_back=None)
    return dict(outcome="neither" if result["exit"] == "closing_minute" else result["exit"],
                net_return=result["net_per_share"] / float(result["entry"]), gave_back=gave_back(result),
                attrition=None)


class Review:
    """Consume the same ordered observations as ordinary replay, with a separate decision clock."""

    def __init__(self, candidates, session, rows, fundamentals):
        self.failed = False
        first = {}
        for row in candidates:
            if row.get("cohort") == "forward" and row.get("promotion_eligible") is False:
                first.setdefault((row["symbol"], row["side"]), row)
        roster = list(first.values())
        self.groups = {name: _first(roster, name, True) for name in GROUPS}
        self.groups["comparison"] = _first(roster, "joint", False)
        self.groups["bearish"] = _first(roster, "short", None)
        self.incomplete = [name for name, rows in self.groups.items() if rows is None]
        for name in self.incomplete:
            self.groups[name] = []
        self.trials, self.cutoffs, self.profiles = {}, {}, {}
        self.books, self.locates = defaultdict(list), {}
        self.shares = ShareEvidence()
        self.day = session.session_date.isoformat()
        self.nominees = {(r["symbol"], r["side"]): r for group in self.groups.values() for r in group}
        if not self.nominees:
            return
        for key, row in self.nominees.items():
            start = source_time(row["time"]).astimezone(EASTERN)
            self.cutoffs[key] = start + WAIT
            profile = row.get("short_evidence")
            if key[1] == "short" and availability(profile, key[0], start) != "unknown":
                self.profiles[key] = profile
        end = max(self.cutoffs.values())
        shorts = {symbol for symbol, side in self.nominees if side == "short"}
        if shorts:
            try:
                self.shares.load(fundamentals, shorts, end + timedelta(microseconds=1))
            except REPLAY_ERRORS:
                # An optional file must not suppress paths or grant a squeeze exemption.
                self.shares = ShareEvidence()
            for now, raw in rows:
                if now > end:
                    break
                if not _known(raw):
                    continue
                for field in ("short_interest", "short_evidence"):
                    if not isinstance(raw.get(field), dict):
                        continue
                    for symbol, item in raw[field].items():
                        key = symbol, "short"
                        if symbol not in shorts or now > self.cutoffs[key]:
                            continue
                        if field == "short_interest":
                            self.shares.add(item, symbol, now)
                        elif availability(item, symbol, now) != "unknown":
                            prev = self.profiles.get(key)
                            if not prev or source_time(item["asof"]) >= source_time(prev["asof"]):
                                self.profiles[key] = item
        for key, cutoff in self.cutoffs.items():
            start = cutoff + timedelta(microseconds=1)
            if start < session.market_open + OPENING_WINDOW:
                pick = dict(symbol=key[0], side=key[1], time=start.isoformat(), short_evidence=self.profiles.get(key))
                self.trials[key] = Path(pick, "forward_finalists")

    def events(self, stream):
        for event in stream:
            if not self.failed:
                try:
                    self._observe(event)
                except REPLAY_ERRORS:
                    self.failed = True
            yield event

    def _observe(self, event):
        if not _known(event) or event.get("unverified_record"):
            return
        now = event["time"]
        if not entry_report_known(event, now):
            return
        for side in ("long", "short"):
            key = event["symbol"], side
            if key not in self.trials:
                continue
            cutoff = self.cutoffs[key]
            path = self.trials[key]
            if event["type"] == "borrow":
                if side == "short" and path.entry is None and observed_borrow(event, now) is not None:
                    path.locate = event
                    if now <= cutoff:
                        self.locates[key] = event
            elif now > cutoff:
                if "exit" not in path.row:
                    path.observe(event)
            elif event["type"] == "quote":
                q = observed_quote(event, now)
                books = self.books[key]
                if q and fresh(q.asof, cutoff, 30) and (not books or q.asof > books[-1].asof):
                    books.append(q)

    def _result(self, key, asof, impaired):
        symbol, side = key
        row, cutoff = self.nominees[key], self.cutoffs[key]
        reason = "impaired" if impaired else "outside_window" if key not in self.trials else None
        if side == "short":
            instrument = availability(self.profiles.get(key), symbol, cutoff)
            locate = observed_borrow(self.locates.get(key), cutoff)
            borrow = "confirmed" if locate else "denied" if locate is False else instrument
            if borrow not in ("confirmed", "easy_to_borrow"):
                reason = reason or "borrow_" + borrow
        else:
            borrow = "not_required"
        snap = row["snapshot"]
        origin = source_time(row.get("observed_at"))
        if (not _known(row) or not _known(snap)
                or not entry_report_known({"asof": origin, **snap}, origin, max_age_seconds=60)
                or not all(isfinite(float(snap[k])) and float(snap[k]) > 0 for k in ("price", "day_high", "day_low"))
                or not float(snap["day_low"]) <= float(snap["price"]) <= float(snap["day_high"])):
            reason = reason or "invalid_signal"
            features = dict(remaining=None, safety=None, persistence=None, retention=None, decision_borrow=borrow)
        else:
            features = _features(row, self.books[key], self.shares.interest(symbol, cutoff), borrow)
        result = self.trials[key].result(asof) if key in self.trials else {}
        return dict(day=self.day, symbol=symbol, side=side, time=cutoff.isoformat(),
                    main=row["main"], rank=row["rank"], watched=row.get("watched"),
                    **features, **_label(result, reason))

    def result(self, asof, impaired):
        if self.failed:
            return invalid()
        rows = {key: self._result(key, asof, impaired) for key in self.nominees}
        slates, finalists = {}, []
        for name, picks in self.groups.items():
            slate = [rows[r["symbol"], r["side"]] for r in picks]
            if name == "bearish":
                slate.sort(key=_bearish)
            if name != "comparison":
                finalists.extend(dict(r, group=name, rank=i, recorded_rank=r["rank"])
                                  for i, r in enumerate(slate[:3], 1))
            slates[name] = [{k: r.get(k) for k in ("symbol", "side", "rank", "main", "watched", "outcome",
                                                       "attrition", "decision_borrow", "decision_books", "squeeze",
                                                       "bid_withdrawal", "failed_bounce")} for r in slate]
        return dict(status="audited", discovery=slates, finalists=finalists,
                    incomplete_rosters=self.incomplete, promotion_eligible=False)


def _depth(slates, n):
    limited = [v[:n] for v in slates]
    full = [v for v in limited if n is None or len(v) == n]
    measured = [v for v in full if all(r["outcome"] != "unmeasured" for r in v)]
    hits = sum(any(r["outcome"] == "target" for r in v) for v in measured)
    return dict(sessions=len(limited), undersized=len(limited) - len(full),
                incomplete=len(full) - len(measured), complete=len(measured),
                target_in_list=hits, any_target_rate=hits / len(measured) if measured else None,
                leader_targets=sum(v[0]["outcome"] == "target" for v in measured))


def discovery(contexts, impaired_days=()):
    """Compare the attainable breadth of the recorded scan, including observations lost to attrition."""
    summary = {}
    observed = {day: c["forward_finalists"] for day, c in contexts.items() if "forward_finalists" in c}
    days = {day: d["discovery"] for day, d in observed.items() if d.get("status") != "invalid"}
    for group in (*GROUPS, "comparison", "bearish"):
        slates = [v[group] for d, v in days.items() if d not in impaired_days and v.get(group)]
        rows = [r for slate in slates for r in slate]
        shorts = [r for r in rows if r["side"] == "short"]
        summary[group] = dict(
            slots=len(rows), subscription_overflow=sum(r["watched"] is False for r in rows),
            incomplete_rosters=sum(group in v.get("incomplete_rosters", ()) for v in observed.values()),
            missing_decision_book=sum(not r.get("decision_books") for r in rows),
            attrition=dict(Counter(r["attrition"] for r in rows if r["attrition"])),
            outcomes=dict(Counter(r["outcome"] for r in rows)),
            borrow=dict(Counter(r["decision_borrow"] for r in shorts)),
            short_signals={name: dict(observed=sum(r.get(name) is not None for r in shorts),
                                      present=sum(r.get(name) is True for r in shorts))
                           for name in ("failed_bounce", "bid_withdrawal", "squeeze")},
            depth={str(n or "all"): _depth(slates, n) for n in DEPTHS},
        )
    return dict(promotion_eligible=False, sessions=len(days), impaired_sessions=len(set(days) & set(impaired_days)),
                missing_forward_rosters=len(contexts) - len(observed), invalid_sessions=len(observed)-len(days),
                groups=summary,
                method="First timestamp per main group, original ordinal order and distinct symbols. "
                       "Comparison uses the separate reach-failed roster. Bearish tests first short nominations "
                       "across both tiers, preferring verified borrow, no observed squeeze, failed bounces and "
                       "bid withdrawal. A squeeze needs dated short interest of at least 10% of float, a higher "
                       "bid and rising bid size. Unknown evidence stays visible. Freeze 15 seconds after nomination. "
                       "Remaining discounts the smaller prior and premarket range by extension. Safety penalizes "
                       "adverse reversal, costs and squeeze. Persistence combines bid trend and depth imbalance. "
                       "Retention uses directional range position and drift from the scan. Simulate one share only "
                       "on a new source quote after decision. Shorts require evidence at decision and entry. "
                       "Giveback measures a positive executable mark after costs ending nonpositive. "
                       "List hits require all requested slots measured. These overlapping lists measure search "
                       "coverage, not a single pick's win rate.")
