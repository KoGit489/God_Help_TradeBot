"""Causal, two-sided fallback ranking shared by the paper monitor and replay.

The opening range uses only observed regular-session samples. The interval
volume-weighted price is a proxy from changes in cumulative volume between
samples. Neither is a claim to have a continuous trade tape. Scores order
alternatives and never authorize an order or represent probabilities.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal
from math import isfinite

from .config import BotConfig
from .fallback_objective import STOP as _STOP, TARGET as _TARGET, execution_priority, objectives, path_evidence
from .paper import Quote
from .schedule import EASTERN, get_trading_session
from .screen import FALLBACK_MIN_VOLUME, MarketSnapshot, fallback_read_score
from .selection_signals import validate, validate_reach, without_reach, without_signals

FALLBACK_RULES = "observed-fallback-v2"
STRATEGIES = ("reversal", "continuation", "breakout", "participation", "paradox")
OBSERVE = timedelta(minutes=15)
RELAX = timedelta(minutes=60)
MANDATORY = timedelta(minutes=90)
_MINUTE = timedelta(minutes=1)


def phase(when: datetime) -> str:
    """Market-relative phases. Closing-minute liquidation always takes priority."""
    if when.utcoffset() is None:
        raise ValueError("fallback requires a dated market clock")
    local = when.astimezone(EASTERN)
    session = get_trading_session(local.date())
    if not session or not session.market_open <= local < session.exit_time:
        return "closed"
    age = local - session.market_open
    if age < OBSERVE:
        return "observation"
    if age < RELAX:
        return "competition"
    return "relaxed" if age < MANDATORY else "mandatory"


def _unit(value: float) -> float:
    return max(0.0, min(value, 1.0))


def shadow_slots(picks: list[dict], when: datetime, session, seen: dict) -> list[dict]:
    """Freeze strategy leaders, a fresh 10am comparison and the first top-three rosters.

    Capture, restart and replay use the same rule. A late first signal never
    doubles as a second independent opportunity.
    """
    from .historical_inputs import valid_symbol
    age = when - session.market_open
    later = session.market_open + timedelta(minutes=30)
    if age < timedelta(0) or when >= session.exit_time:
        raise ValueError("out-of-session fallback roster")
    slots = []
    for p in picks:
        symbol, strategy, side = p["symbol"], p["strategy"], p["side"]
        if (strategy not in STRATEGIES or side not in ("long", "short")
                or not valid_symbol(symbol) or len(symbol) > 20
                or type(p["score"]) not in (float, int) or not isfinite(p["score"])
                or any(p.get(k, False) is not False for k in ("inferred", "synthetic", "delayed", "promotion_eligible"))
                or strategy != "paradox" and age < OBSERVE
                or strategy == "participation" and age < MANDATORY):
            raise ValueError("invalid fallback roster")
    for p in sorted(picks, key=lambda p: (-p["score"], p["symbol"])):
        key = p["strategy"], p["side"]
        first = seen.get((*key, "first"))
        if first and not first < later <= when:
            continue
        clock = "after_10" if first else "first"
        if (*key, clock) not in seen:
            seen[(*key, clock)] = when
            slots.append(dict(p, clock=clock))
    # The first ranked roster in each direction can arrive at a different
    # time. Never supplement a thin roster with a later observation. The
    # same symbol can supply multiple diagnostics but needs only one feed.
    selected = {(s["strategy"], s["side"], s["symbol"]): s for s in slots}
    for item in slots:
        item.pop("ranks", None)
    for side in (None, "long", "short"):
        model = "competition" if side is None else "competition_" + side
        key = ("ranking", model, "first")
        if key in seen:
            continue
        numbered = {}
        for pick in picks:
            if pick["strategy"] == "paradox" or side and pick["side"] != side:
                continue
            rank = pick.get("evidence", {}).get("side_rank" if side else "joint_rank")
            if rank is None:
                continue
            if type(rank) is not int or not 1 <= rank <= 3 or rank in numbered:
                raise ValueError("invalid fallback rank")
            numbered[rank] = pick
        if not numbered:
            continue
        if (sorted(numbered) != list(range(1, len(numbered)+1))
                or len({p["symbol"] for p in numbered.values()}) != len(numbered)):
            raise ValueError("incoherent fallback ranking")
        seen[key] = when
        for rank, pick in sorted(numbered.items()):
            item = (pick["strategy"], pick["side"], pick["symbol"])
            if item not in selected:
                selected[item] = dict(pick, clock="contender", ranks={})
                slots.append(selected[item])
            selected[item].setdefault("ranks", {})[model] = rank
    return slots


@dataclass(frozen=True)
class FallbackPick:
    snapshot: MarketSnapshot
    side: str
    strategy: str
    score: float
    evidence: dict

    @property
    def symbol(self) -> str:
        return self.snapshot.symbol

    @property
    def profile(self) -> str:
        """Side is already the intended position, including on the diagnostic inverse."""
        return f"fallback_{self.strategy}_{self.side}"

    def price_anchor(self) -> float | None:
        """One durable boundary per setup, also used after a restart during allocation."""
        if self.strategy == "participation":
            return None
        short = self.side == "short"
        anchors = [self.evidence.get("previous"), self.evidence.get("interval_vwap_proxy")]
        if self.strategy == "breakout":
            anchors.append(self.evidence.get("opening_low" if short else "opening_high"))
        return (min if short else max)((v for v in anchors if v is not None and isfinite(v) and v > 0),
                                       default=None)

    def still_valid(self, quote: Quote) -> bool:
        """Reject a broken pattern only if the entire new book has crossed its anchor."""
        value = self.price_anchor()
        return value is None or (quote.bid <= Decimal(str(value)) if self.side == "short"
                                 else quote.ask >= Decimal(str(value)))

    def execution_score(self, quote: Quote, *, budget: Decimal | None = None) -> float:
        """Re-rank the monitor's fresh, executable books. No spread veto or sizing changes."""
        bid, ask = float(quote.bid), float(quote.ask)
        if quote.symbol != self.symbol or not 0 < bid <= ask or not isfinite(ask):
            return float("-inf")
        midpoint = (bid + ask) / 2
        # Cost of crossing both sides plus the replay's fee and slippage assumptions.
        friction = (ask - bid + 0.01) / midpoint + 0.0004
        sizes = (float(quote.bid_volume or 0), float(quote.ask_volume or 0))
        depth_value = min(sizes) * midpoint if all(isfinite(x) and x >= 1 for x in sizes) else 0
        liquidity = depth_value / (depth_value + FALLBACK_MIN_VOLUME)
        if budget is not None and budget > 0:
            # Also compare displayed entry-side dollars against this campaign's actual budget.
            opposing = sizes[0] * bid if self.side == "short" else sizes[1] * ask
            liquidity = (liquidity + _unit(opposing / float(budget))) / 2
        distance = abs(midpoint / self.snapshot.price - 1)
        return execution_priority(self.evidence, self.score, friction, distance, liquidity)


@dataclass
class _Tape:
    # Keep a bounded rolling history, with at most one final sample per minute.
    samples: deque = field(default_factory=lambda: deque(maxlen=16))
    opening_high: float | None = None
    opening_low: float | None = None
    opening_minutes: set[int] = field(default_factory=set)
    opening_from_m5: bool = False
    current: bool = False

    def add(self, minute: int, price: float, volume: int) -> None:
        if self.samples and volume == self.samples[-1][2]:
            # A repeated poll in the same minute is idempotent. Never turn a
            # stale price or a price-only revision into another traded interval.
            self.current = self.samples[-1][:2] == (minute, price)
            return
        self.current = True
        if self.samples and volume < self.samples[-1][2]:
            # A reset breaks the cumulative volume series and invalidates the old range.
            self.samples.clear()
            self.opening_minutes.clear()
            self.opening_high = self.opening_low = None
            self.opening_from_m5 = False
        if self.samples and self.samples[-1][0] == minute:
            self.samples.pop()
        while self.samples and self.samples[0][0] < minute - 15:
            self.samples.popleft()
        if self.samples and minute - self.samples[-1][0] > 5:
            self.samples.clear()
        self.samples.append((minute, price, volume))
        if 0 <= minute < 15:
            self.opening_minutes.add(minute)
            self.opening_high = max(self.opening_high or price, price)
            self.opening_low = min(self.opening_low or price, price)

    def signals(self, snapshot: MarketSnapshot) -> dict:
        path = list(self.samples)
        intervals = list(zip(path, path[1:]))
        volume = path[-1][2] - path[0][2]
        vwap = (sum((b[2] - a[2]) * (b[1] + a[1]) / 2 for a, b in intervals) / volume
                if volume > 0 else None)
        moves = [b[1] - a[1] for a, b in intervals]
        total = sum(abs(move) for move in moves)
        trend = sum(moves) / total if self.current and total else 0.0
        last = moves[-1] if moves else 0.0
        prior = moves[-2] if len(moves) >= 2 else 0.0
        pulse = None
        if len(intervals) >= 2:
            a, b = intervals[-1]
            rate = (b[2] - a[2]) / (b[0] - a[0])
            earlier = (a[2] - path[0][2]) / (a[0] - path[0][0])
            pulse = rate / earlier
        enough_range = self.opening_from_m5 or (
            len(self.opening_minutes) >= 3 and min(self.opening_minutes) <= 5
            and max(self.opening_minutes) >= 10 and self.opening_low < self.opening_high)
        previous = path[-2][1] if len(path) > 1 else path[0][1]
        return {
            **path_evidence(path, intervals, volume, self.current),
            "opening_high": self.opening_high if enough_range else None,
            "opening_low": self.opening_low if enough_range else None,
            "opening_from_m5": self.opening_from_m5,
            "interval_vwap_proxy": vwap, "relative_volume": snapshot.relative_volume,
            "matched_volume": snapshot.same_time_relative_volume,
            "market_strength": snapshot.market_relative_strength,
            **(dict(benchmark_return_pct=snapshot.benchmark_return_pct, selection_asof=snapshot.selection_asof,
                    selection_rules=snapshot.selection_rules, selection_history_days=snapshot.selection_history_days)
               if snapshot.market_relative_strength is not None or snapshot.same_time_relative_volume is not None else {}),
            "prior_session_range": snapshot.prior_session_range,
            "from_open": snapshot.price / snapshot.open_price - 1 if snapshot.open_price else None,
            "volume_pulse": pulse, "trend": trend, "last_move": last, "prior_move": prior,
            "intervals": len(intervals), "previous": previous,
            "active": self.current and len(intervals) >= 2,
            "travel": total / snapshot.price,
        }


def _valid(s: MarketSnapshot) -> bool:
    return (isinstance(s.symbol, str) and bool(s.symbol.strip())
        and all(type(value) in (int, float) and isfinite(value) for value in (
        s.price, s.volume, s.average_volume, s.change_percent, s.day_low, s.day_high, s.bid, s.ask))
        and 0 < s.day_low <= s.price <= s.day_high and 0 < s.bid <= s.ask
        and s.volume > 0 and s.average_volume >= 0
        and all(v is None or type(v) in (int, float) and isfinite(v) and v > 0 for v in (s.open_price, s.previous_close)))


def _quality(s: MarketSnapshot, e: dict, level: int) -> float:
    # A missed fallback review adds weight to turnover and execution costs even
    # when scores differ. The daily participation tier stays available.
    turnover = s.price * s.volume
    dollar_volume = turnover / (turnover + FALLBACK_MIN_VOLUME * 10)
    cost = _unit(1 - s.spread_percent / (_STOP * 100)) if s.live_quote_available else 0.5
    activity = _unit((e["matched_volume"] if e["matched_volume"] is not None else s.relative_volume) / 2)
    weight = 1 + min(4, max(0, level)) / 4
    return (weight * (dollar_volume + cost) + activity) / (2 * weight + 1)


def _strategies(s, e, direction, relaxation):
    """Fixed mirrored tests for signed continuation, reversal and opening breaks."""
    if not e["active"] or direction * e["last_move"] <= 0:
        return
    volume = e["matched_volume"] if e["matched_volume"] is not None else e["relative_volume"]
    if volume < 1 - relaxation or e["volume_pulse"] < 1 - relaxation:
        return
    if direction * (s.price - e["interval_vwap_proxy"]) <= 0:
        return
    momentum = direction * (e["from_open"] or 0)
    two_moves = direction * e["prior_move"] > 0
    if not two_moves and relaxation < 0.5:
        return
    # A fade requires a material prior move in the opposite direction, then
    # actual directional recovery. Weakness alone never qualifies.
    reference = s.previous_close or s.open_price
    if reference and direction * (e["previous"] / reference - 1) <= -_STOP:
        yield "reversal"
    if 0 < momentum <= _TARGET + 1e-12 and direction * e["trend"] > 0:
        yield "continuation"
    edge = e["opening_high"] if direction > 0 else e["opening_low"]
    if (edge is not None and direction * (e["previous"] - edge) <= 0
            and direction * (s.price - edge) > 0 and e["volume_pulse"] >= 1):
        yield "breakout"


def _participation_side(s, e, allow_shorts):
    # The final tier also accepts sparse or flat observations. Break a genuinely
    # neutral tie long to avoid relying on an unobserved borrow decision.
    votes = (e["trend"], e["from_open"] or 0, e["market_strength"] or 0, s.change_percent)
    margin = sum((x > 0) - (x < 0) for x in votes)
    return "short" if allow_shorts and margin < 0 else "long"


def _reserve(s, evidence, allow_shorts, profile, remaining):
    """Keep the existing sparse vote. Resolve conflicts on fresh observations.

    A large opening gap can dominate both change and open-to-now votes after
    the stock has turned. Compare the opposite side only if the recent path
    and its latest interval both support it. A tie preserves the prior vote.
    """
    side = _participation_side(s, evidence, allow_shorts)
    original = objectives(s, evidence, side, profile, remaining)
    sign = 1 if side == "long" else -1
    if (allow_shorts and evidence["active"] and sign * evidence["trend"] < 0
            and sign * evidence["last_move"] < 0):
        other = "short" if side == "long" else "long"
        alternate = objectives(s, evidence, other, profile, remaining)
        if alternate["before_depth"] > original["before_depth"]:
            return FallbackPick(s, other, "participation", alternate["before_depth"], alternate)
    return FallbackPick(s, side, "participation", original["before_depth"], original)


class FallbackEngine:
    """Feed the same timestamped snapshot batches in live and historical order."""

    def __init__(self):
        self._last: datetime | None = None
        self._tapes: dict[str, _Tape] = {}
        self.shadow: list[FallbackPick] = []

    def observe(self, snapshots, when) -> None:
        self._update(snapshots, when)

    def completed_opening_range(self, symbol: str, when: datetime, low: float, high: float) -> bool:
        """Historical bars only. Attach the three completed M5 bars' high and low.

        The caller supplies the range after processing the 09:45 close. The
        first possible breakout against that reference is a subsequent bar.
        Never fabricate observations at the open or change a pick already made.
        """
        if when.utcoffset() is None or when != self._last:
            return False
        session = get_trading_session(when.astimezone(EASTERN).date())
        tape = self._tapes.get(symbol)
        if (not session or when != session.market_open + OBSERVE or not tape or not tape.current
                or [s[0] for s in tape.samples] != [5, 10, 15]
                or not all(type(v) in (int, float) and isfinite(v) for v in (low, high))
                or not 0 < low < high or any(not low <= s[1] <= high for s in tape.samples)):
            return False
        if tape.opening_from_m5:
            return (low, high) == (tape.opening_low, tape.opening_high)
        tape.opening_low, tape.opening_high = low, high
        tape.opening_from_m5 = True
        return True

    def _update(self, snapshots, when):
        self.shadow = []
        if phase(when) == "closed" or self._last and when < self._last:
            return {}
        local = when.astimezone(EASTERN)
        if not self._last or local.date() != self._last.date():
            self._tapes.clear()
        session = get_trading_session(local.date())
        minute = (local - session.market_open) // _MINUTE
        batch = {}
        for s in snapshots:
            if not _valid(s):
                continue
            if s.symbol in batch and batch[s.symbol] != s:
                batch[s.symbol] = None
            else:
                batch[s.symbol] = s
        result = {}
        for symbol, snapshot in batch.items():
            if not snapshot:
                continue
            try:
                result[symbol] = validate(snapshot, local)
            except (ValueError, TypeError, OverflowError):
                result[symbol] = without_signals(snapshot)
            try:
                result[symbol] = validate_reach(result[symbol], local)
            except (ValueError, TypeError, OverflowError):
                result[symbol] = without_reach(result[symbol])
            tape = self._tapes.setdefault(symbol, _Tape())
            tape.add(minute, snapshot.price, snapshot.volume)
        self._last = local
        return result

    def rank(self, snapshots: list[MarketSnapshot], when: datetime, config: BotConfig, *,
             level: int = 0, allow_shorts: bool | None = None) -> list[FallbackPick]:
        """Best eligible approach per symbol. Shadow also retains the first three per side."""
        batch = self._update(snapshots, when)
        if not batch or not config.allow_fallback:
            return []
        shortable = config.allow_shorts and allow_shorts is not False
        mode = phase(when)
        session = get_trading_session(self._last.date())
        remaining = (session.exit_time - self._last) / _MINUTE
        relaxation = _unit((self._last - session.market_open - RELAX) / (MANDATORY - RELAX))
        choices = []
        for symbol, s in batch.items():
            if (not config.accepts_price(s.price) or s.live_quote_available
                    and not config.accepts_spread(s.spread_percent, config.fallback_max_spread_percent)):
                continue
            old = fallback_read_score(s, config)
            if old is not None and (s.change_percent < 0 or shortable):
                choices.append(FallbackPick(s, "long" if s.change_percent < 0 else "short",
                                            "paradox", 1 - old, {"weakness_score": old}))
            if mode == "observation":
                continue
            e = self._tapes[symbol].signals(s)
            quality = _quality(s, e, level)
            e.update(phase=mode, quality=quality, review_level=level)
            if mode == "mandatory":
                choices.append(_reserve(s, e, shortable, config.selection_profile, remaining))
            if s.volume < FALLBACK_MIN_VOLUME:
                continue
            for side, sign in (("long", 1), ("short", -1)):
                if sign < 0 and not shortable:
                    continue
                setups = list(_strategies(s, e, sign, relaxation))
                if setups:
                    evidence = objectives(s, e, side, config.selection_profile, remaining)
                    for strategy in setups:
                        choices.append(FallbackPick(s, side, strategy, evidence["before_depth"], evidence))
        # At and after the deadline, keep confirmed patterns ahead of the
        # sparse-data participation reserve. The reserve still covers every
        # tradable name if no signal or no executable signal book is found.
        choices.sort(key=lambda p: (p.strategy == "participation", -p.score, p.symbol, p.strategy, p.side))
        leaders, live = {}, {}
        for pick in choices:
            leaders.setdefault((pick.strategy, pick.side), pick)
            if pick.strategy == "paradox":
                continue
            live.setdefault(pick.symbol, pick)
        # Use the actual pre-book order including deterministic ties and the
        # mandatory reserve's lower priority. A symbol may have several setup
        # labels. Only its live nomination gets a rank.
        shadows = {(p.symbol, p.profile): p for p in leaders.values()}
        counts = {"long": 0, "short": 0}
        for rank, (symbol, pick) in enumerate(live.items(), 1):
            if counts[pick.side] >= 3:
                continue
            counts[pick.side] += 1
            evidence = dict(pick.evidence, side_rank=counts[pick.side])
            if rank <= 3:
                evidence["joint_rank"] = rank
            live[symbol] = shadows[symbol, pick.profile] = replace(pick, evidence=evidence)
        self.shadow = list(shadows.values())
        return list(live.values())
