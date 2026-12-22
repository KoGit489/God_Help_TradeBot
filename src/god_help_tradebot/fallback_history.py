"""Fixed-clock fallback research with completed five-minute bars, never promotion evidence."""
from __future__ import annotations

from collections import Counter, defaultdict, deque
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from statistics import mean

from . import candidate_quality
from .exits import FALLBACK_STOP, FALLBACK_TARGET
from .fallback import FallbackEngine, FALLBACK_RULES
from .fallback_features import FEATURE_RULES, FIELDS, features
from .reach_study import _prints
from .schedule import get_trading_session
from .screen import MarketSnapshot
from .selection_signals import BENCHMARKS, INTERVAL, LOOKBACK, MAX_HISTORY, MIN_HISTORY, REACH_RULES, SELECTION_RULES

RULES = f"{FALLBACK_RULES}-fixed-m5-{FALLBACK_TARGET}-{FALLBACK_STOP}-v2-{candidate_quality.RULES}"
CLOCKS = (15, 30, 60, 90)
SIDES = ("joint", "long", "short")


def _label(path, decision, end, side, config):
    """Enter at the next open proxy. Stop on ambiguity. A missing bar before resolution censors the label."""
    stamp = decision.timestamp()
    if stamp not in path or not config.accepts_price(path[stamp][0]):
        return "unmeasured", None
    basis = Decimal(str(path[stamp][0]))
    sign = 1 if side == "long" else -1

    def price(change):
        raw = basis * (1 + sign * change)
        tick = Decimal(".01") if raw >= 1 else Decimal(".0001")
        return float(raw.quantize(tick, rounding=ROUND_CEILING if sign > 0 else ROUND_FLOOR))

    target, stop = price(FALLBACK_TARGET), price(-FALLBACK_STOP)
    while stamp < end.timestamp():
        bar = path.get(stamp)
        if bar is None:
            return "unmeasured", None
        _, high, low, close, _ = bar
        stopped = low <= stop if sign > 0 else high >= stop
        reached = high >= target if sign > 0 else low <= target
        if stopped:
            return ("ambiguous_stop" if reached else "stop"), None
        if reached:
            return "target", None
        stamp += 300
    return "neither", sign * (close / float(basis) - 1)


def _benchmark(archive, bell, when, markets):
    key = ("fallback", when)
    if key not in markets:
        returns = []
        for ticker in BENCHMARKS:
            rows = _prints(*archive._load(ticker), bell, when)
            if len(rows) != (when - bell) / INTERVAL:
                break
            returns.append(rows[(when - INTERVAL).timestamp()][3] / rows[bell.timestamp()][0] - 1)
        markets[key] = mean(returns) if len(returns) == len(BENCHMARKS) else None
    return markets[key]


class StockHistory:
    """Bounded history for one ticker. Freeze the score before inspecting its future bars."""

    def __init__(self):
        self.history = deque(maxlen=MAX_HISTORY)
        self.records = []
        self.adaptive = []
        self.days = []

    def add(self, archive, symbol, path, bell, end, known, close, prior_range, markets, config):
        if not path:
            return
        day = bell.date().isoformat()
        if known:
            self.days.append(day)
        prefixes = {}
        prefix = []
        volume = 0
        high, low = 0., float("inf")
        engine = FallbackEngine()
        for minutes in range(5, CLOCKS[-1] + 1, 5):
            when = bell + timedelta(minutes=minutes)
            bar = path.get((when - INTERVAL).timestamp())
            if not bar or when >= end:
                break
            prefix.append(bar)
            volume += bar[4]
            high, low = max(high, bar[1]), min(low, bar[2])
            if minutes in CLOCKS:
                prefixes[minutes] = volume
            if not known:
                continue
            price = bar[3]
            opening = path[bell.timestamp()][0]
            previous = close[3] if close else None
            # Previous-close change can affect the mandatory vote. Do not guess it.
            if previous is None:
                continue
            prior = [p[minutes] for t, p in self.history if minutes in p and bell - LOOKBACK <= t < bell]
            matched = volume / mean(prior) if len(prior) >= MIN_HISTORY else None
            benchmark = _benchmark(archive, bell, when, markets) if minutes in CLOCKS else None
            strength = (price / opening - 1 - benchmark) * 100 if benchmark is not None else None
            # Last marks are required by the snapshot shape. The live-quote flag
            # prevents them from receiving spread credit or being used as fills.
            snapshot = MarketSnapshot(symbol, price, 100 * (price / previous - 1), int(volume), 0,
                                      price, price, low, high, open_price=opening, previous_close=previous,
                                      live_quote_available=False, same_time_relative_volume=matched,
                                      market_relative_strength=strength, selection_history_days=len(prior),
                                      benchmark_return_pct=benchmark * 100 if benchmark is not None else None,
                                      selection_asof=when.isoformat(), selection_rules=SELECTION_RULES,
                                      prior_session_range=prior_range, reach_asof=bell.isoformat(), reach_rules=REACH_RULES)
            if minutes not in CLOCKS:
                engine.observe([snapshot], when)
                continue
            picks = engine.rank([snapshot], when, config)
            if minutes == 15:
                engine.completed_opening_range(symbol, when, low, high)
            if not picks:
                continue
            pick = picks[0]
            from .signal_features import fallback as adaptive_features
            projected = adaptive_features(pick, when)
            quality = candidate_quality.fallback(pick, when)
            inputs = features(pick.side, pick.evidence, when, get_trading_session(bell.date()),
                              price=price, low=low, high=high, volume=volume, prefix=prefix)
            outcome, mark = _label(path, when, end, pick.side, config)
            self.adaptive.append(dict(day=day, symbol=symbol, side=pick.side, tier="fallback",
                                      time=when.isoformat(), score=pick.score, strategy=pick.strategy,
                                      population="profile", quality=quality, outcome=outcome, **projected))
            self.records.append(dict(day=day, symbol=symbol, side=pick.side, strategy=pick.strategy,
                                     minutes=minutes, score=pick.score, volume=volume, finalist=inputs,
                                     outcome="stop" if outcome == "ambiguous_stop" else outcome,
                                     ambiguous_stop=outcome == "ambiguous_stop", last_mark=mark))
        self.history.append((bell, prefixes))


def _rank(rows, model):
    # Only compare candidates from the same clock. The benchmark orders the
    # same set by observed cumulative volume without inspecting the outcome.
    return sorted(rows, key=lambda r: (r["strategy"] == "participation",
                  -r["score"] if model == "expanded" else -r["volume"], r["symbol"]))


def _summary(groups):
    first = [g[0] for g in groups if g]
    counts = Counter(r["outcome"] for r in first)
    measured = len(first) - counts["unmeasured"]
    marked = [r["last_mark"] for r in first if r["last_mark"] is not None]
    triples = [g for g in groups if len(g) >= 3 and all(r["outcome"] != "unmeasured" for r in g[:3])]
    return dict(days=len(groups), selected=len(first), complete=measured, targets=counts["target"],
                target_rate=counts["target"] / measured if measured else None, stops=counts["stop"],
                ambiguous_stops=sum(r["ambiguous_stop"] for r in first), unresolved=counts["neither"],
                unmeasured=counts["unmeasured"], positive_last_marks=sum(x > 0 for x in marked),
                mean_last_mark_pct=100 * mean(marked) if marked else None,
                complete_triples=len(triples), top_three_hits=sum(any(r["outcome"] == "target" for r in g[:3])
                                                                  for g in triples))


def compare(records, days, tracked_through, warmup=20):
    by_day = defaultdict(list)
    for row in records:
        by_day[row["day"], row["minutes"]].append(row)
    dates = sorted(set(days))
    forward, clocks, first, finalists = [], {}, {}, []
    for model in ("competition", "expanded"):
        first[model] = {}
        for side in SIDES:
            daily = {}
            for minute in CLOCKS:
                groups = []
                for day in dates:
                    picks = _rank([r for r in by_day[day, minute] if side == "joint" or r["side"] == side], model)
                    if picks:
                        daily.setdefault(day, picks)
                    groups.append(picks)
                if model == "expanded":
                    clocks.setdefault(str(minute), {})[side] = _summary(groups[warmup:])
            first[model][side] = _summary([daily.get(day, []) for day in dates[warmup:]])
            if side == "joint":
                for day, picks in daily.items():
                    # Leave the complete row shape in the original sealed plan unchanged.
                    for i, r in enumerate(picks[:3], 1):
                        legacy = dict(r, model=model, rank=i)
                        legacy.pop("finalist", None)
                        forward.append(legacy)
            if model == "expanded":
                for day, picks in daily.items():
                    bell = get_trading_session(date.fromisoformat(day)).market_open
                    at = bell + timedelta(minutes=picks[0]["minutes"])
                    for i, r in enumerate(picks[:3], 1):
                        finalists.append(dict(day=day, group=side, rank=i, symbol=r["symbol"], side=r["side"],
                                              time=at.isoformat(), outcome=r["outcome"], gave_back=None,
                                              net_return=r["last_mark"] if r["outcome"] == "neither" else None,
                                              **r.get("finalist", dict.fromkeys(FIELDS))))
    return dict(rules=RULES, promotion_eligible=False, session_days=dates, tracked_through=tracked_through,
                status="measured" if len(dates) > warmup else "waiting_for_history",
                sessions=len(dates), out_of_sample_sessions=max(0, len(dates)-warmup), forward_rows=forward,
                first_signal=first, by_minutes_after_open=clocks, finalists=finalists,
                method="Prior sightings only. Compare first signal with volume ranking on the same roster. "
                       "Independent fixed clocks overlap. Require uninterrupted completed bars from the open "
                       "and a prior close. Use matched cumulative volume from 3 to 5 previous sessions. "
                       "Enter at next open for diagnosis only. Count simultaneous touches as stops. "
                       "A missing path never replaces the leader. Last marks are at 15:55 ET or 12:55 ET "
                       "on half days. These bars cannot prove closing-minute profit, borrow, depth or fills.")
