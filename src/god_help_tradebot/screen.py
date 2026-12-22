from dataclasses import dataclass, field
from math import isfinite, log2
from typing import TypeGuard

from .config import BotConfig
from .selection_policy import RANK_WEIGHTS


@dataclass(frozen=True)
class MarketSnapshot:
    symbol: str
    price: float
    change_percent: float
    volume: int
    average_volume: int
    bid: float
    ask: float
    day_low: float
    day_high: float
    open_price: float | None = None
    previous_close: float | None = None
    overnight_price: float | None = None
    overnight_change_ratio: float | None = None
    overnight_volume: float | None = None
    extended_price: float | None = None
    extended_change_ratio: float | None = None
    extended_volume: float | None = None
    live_quote_available: bool = True
    # Best live rank on the session's Top Gainer / Top Loser lists (1 = top), if listed.
    gainer_rank: int | None = None
    loser_rank: int | None = None
    same_time_relative_volume: float | None = None
    market_relative_strength: float | None = None
    selection_history_days: int = 0
    selection_asof: str | None = None
    selection_rules: str | None = None
    mover_rank_rules: str | None = None
    # +30% reach evidence (`selection_signals.reach`): median prior regular-session range and today's premarket
    # range, both percent; `reach_asof` is the bar cutoff that produced them.
    prior_session_range: float | None = None
    premarket_range: float | None = None
    reach_asof: str | None = None
    reach_rules: str | None = None
    # Mean SPY/QQQ return (percentage points) from the same completed window as market_relative_strength.
    benchmark_return_pct: float | None = None
    # Final completed premarket candle tested an earlier extreme. None means no verified test.
    premarket_high_rejected: bool | None = None
    premarket_low_rejected: bool | None = None
    # Provenance only. Do not change candidate comparisons or scoring.
    discovery_sources: tuple[str, ...] = field(default=(), compare=False, repr=False)

    @property
    def gap_percent(self) -> float | None:
        if not _positive_price(self.open_price) or not _positive_price(self.previous_close):
            return None
        return (self.open_price / self.previous_close - 1) * 100

    @property
    def from_open_percent(self) -> float | None:
        if not _positive_price(self.open_price) or not _positive_price(self.price):
            return None
        return (self.price / self.open_price - 1) * 100

    @property
    def relative_volume(self) -> float:
        return self.volume / self.average_volume if self.average_volume else 0.0

    @property
    def spread_percent(self) -> float:
        if not self.live_quote_available:
            return float("inf")
        spread = 200 * (self.ask - self.bid) / (self.ask + self.bid) if 0 < self.bid <= self.ask else float("inf")
        return round(spread, 4)

    @property
    def range_position(self) -> float:
        day_range = self.day_high - self.day_low
        return (self.price - self.day_low) / day_range if day_range > 0 else 0.0


@dataclass(frozen=True)
class RankedCandidate:
    snapshot: MarketSnapshot
    score: float


def _positive_price(value: float | None) -> TypeGuard[float]:
    return value is not None and isfinite(value) and value > 0


# These range filters measure movement, not the probability or direction of the next move.
REACH_MIN_PRIOR_RANGE = 25.0
REACH_MIN_PREMARKET_RANGE = 30.0
FALLBACK_MIN_VOLUME = 50_000


def reach_ready(snapshot: MarketSnapshot) -> bool:
    prior, premarket = snapshot.prior_session_range, snapshot.premarket_range
    return (prior is not None and premarket is not None and isfinite(prior) and isfinite(premarket)
            and prior >= REACH_MIN_PRIOR_RANGE and premarket >= REACH_MIN_PREMARKET_RANGE)


def fallback_read_score(snapshot: MarketSnapshot, config: BotConfig) -> float | None:
    """Score eligible bullish and bearish reads on the same scale before inverting the trade."""
    if (not snapshot.symbol.strip() or not config.accepts_price(snapshot.price)
            or not all(isfinite(value) for value in (
                snapshot.change_percent, snapshot.volume, snapshot.average_volume,
                snapshot.bid, snapshot.ask, snapshot.day_high, snapshot.day_low))
            or snapshot.day_high < snapshot.day_low or snapshot.average_volume < 0
            or snapshot.change_percent == 0 or snapshot.volume < FALLBACK_MIN_VOLUME
            or not 0 < snapshot.bid <= snapshot.ask
            or snapshot.live_quote_available and not config.accepts_spread(
                snapshot.spread_percent, config.fallback_max_spread_percent)):
        return None
    side = "long" if snapshot.change_percent > 0 else "short"
    score = explosive_score(snapshot, side, config.selection_profile)
    return score if isfinite(score) else None


@dataclass(frozen=True)
class ProfiledCandidate:
    """A ranked candidate tagged with the profile that selected it."""

    candidate: RankedCandidate
    profile: str


def opening_objectives(item: ProfiledCandidate, config: BotConfig) -> tuple[float, float]:
    """Fixed, pre-entry ranking proxies for reaching the bracket and retaining a gain.

    The profile already contributes direction and participation. Discount a
    volatile but costly signal and require both current and earlier range for
    a movement bonus. A missing input cannot earn that bonus. No path labels,
    final ranks, forecast probabilities or execution authority enter here.
    """
    snap = item.candidate.snapshot
    sign = -1 if item.profile in ("fade", "loser") else 1
    target = config.target_pct * 100
    stop = config.stop_pct * 100
    spread = snap.spread_percent if snap.live_quote_available else None
    # Model the round trip as two half spreads plus the same commission
    # and slippage assumptions as the reference replay.
    friction = 1 / snap.price + 0.04
    if spread is not None and isfinite(spread):
        friction += spread
    safety = stop / (stop + friction)
    if not snap.live_quote_available:
        safety *= .5
    room = 0.0
    if reach_ready(snap):
        excess = min(snap.premarket_range - REACH_MIN_PREMARKET_RANGE,
                     snap.prior_session_range - REACH_MIN_PRIOR_RANGE)
        room = excess / (target + excess)
    strength = snap.market_relative_strength
    relative = 0.5
    if strength is not None and isfinite(strength):
        relative += .5 * sign * strength / (stop + abs(strength))
    drift = snap.from_open_percent
    continuation = .5
    if drift is not None and isfinite(drift):
        continuation += .5 * sign * drift / (stop + abs(drift))
    # Use bounded inputs. Estimate retention from directional follow-through
    # and round-trip cost. Both directions use the same target and risk scale.
    retention = safety * (relative + continuation) / 2
    setup = max(0.0, min(1.0, item.candidate.score))
    primary = setup * (1 + room) / 2 * safety * (1 + relative) / 2
    return round(primary, 8), round(retention, 8)


def rank_opening_profiles(
    snapshots: list[MarketSnapshot], config: BotConfig, *,
    allow_shorts: bool | None = None, require_reach: bool = True,
) -> list[ProfiledCandidate]:
    """Shared opening ranks before confirmation, live depth and mover-review checks.

    Only the history collector may bypass the range gate, to decide whose bars to request.
    A ticker can have multiple profiles with different confirmation requirements.
    """
    if require_reach:
        snapshots = [s for s in snapshots if reach_ready(s)]
    screens = [("prepop", screen_prepop_candidates), ("momentum", screen_candidates)]
    shorts_enabled = config.allow_shorts if allow_shorts is None else allow_shorts
    if shorts_enabled:
        screens.extend([("fade", screen_fade_candidates), ("loser", screen_loser_candidates)])
    priority = {name: i for i, (name, _) in enumerate(screens)}
    ranked = [ProfiledCandidate(candidate, name) for name, screen in screens
              for candidate in screen(snapshots, config) if isfinite(candidate.score)]
    if config.timed_trailing_mode:
        from .target_objective import priority as target_priority
        scored = [(item, *opening_objectives(item, config)) for item in ranked]
        scored.sort(key=lambda row: (-target_priority(row[1], row[2]), -row[1], -row[0].candidate.score,
                                     priority[row[0].profile], row[0].candidate.snapshot.symbol))
        return [ProfiledCandidate(RankedCandidate(item.candidate.snapshot, target_priority(primary, retention)), item.profile)
                for item, primary, retention in scored]
    return sorted(ranked, key=lambda item: (-item.candidate.score, priority[item.profile], item.candidate.snapshot.symbol))


def _aligned(snapshot: MarketSnapshot, config: BotConfig, *, short: bool = False) -> bool:
    """Do not take an opening read against an observed reversal since the open."""
    if not config.timed_trailing_mode:
        return True
    if not (0 < snapshot.day_low <= snapshot.price <= snapshot.day_high
            and (not short or snapshot.day_low < snapshot.day_high)
            and all(map(isfinite, (snapshot.day_high, snapshot.change_percent, snapshot.bid,
                                  snapshot.ask, snapshot.volume, snapshot.average_volume)))):
        return False
    opening = snapshot.open_price
    if opening is None:
        return True
    return _positive_price(opening) and (snapshot.price <= opening if short else snapshot.price >= opening)


def screen_candidates(
    snapshots: list[MarketSnapshot],
    config: BotConfig,
) -> list[RankedCandidate]:
    candidates = [snapshot for snapshot in snapshots if _passes_filters(snapshot, config)]
    ranked = []
    for snapshot in candidates:
        score = explosive_score(snapshot, profile=config.selection_profile)
        if config.timed_trailing_mode and _gainer_continuation(snapshot):
            score = round(score + 0.05, 4)
        ranked.append(RankedCandidate(snapshot, score))
    return sorted(ranked, key=lambda candidate: candidate.score, reverse=True)


def _gainer_continuation(snapshot: MarketSnapshot) -> bool:
    """Distinguish a continuing advance from a gap that is already fading."""
    return (_positive_price(snapshot.open_price) and snapshot.price > snapshot.open_price
            and 0.75 <= snapshot.range_position <= 1)


def _loser_continuation(snapshot: MarketSnapshot) -> bool:
    """A large gap down cannot qualify on the gap alone."""
    return (_positive_price(snapshot.open_price) and snapshot.price < snapshot.open_price
            and snapshot.day_high > snapshot.day_low and 0 <= snapshot.range_position <= 0.25)


def _passes_filters(snapshot: MarketSnapshot, config: BotConfig) -> bool:
    return (
        bool(snapshot.symbol.strip())
        and _aligned(snapshot, config)
        and config.accepts_price(snapshot.price)
        and isfinite(snapshot.change_percent) and config.min_change_percent <= snapshot.change_percent
        and (snapshot.change_percent <= config.momentum_max_change_percent
             or config.timed_trailing_mode and _gainer_continuation(snapshot))
        and snapshot.volume >= config.min_average_volume
        and snapshot.relative_volume >= config.min_relative_volume
        and 0 < snapshot.bid <= snapshot.ask
        and (not snapshot.live_quote_available or config.accepts_spread(snapshot.spread_percent))
        and 0 <= snapshot.range_position <= 1
    )


def explosive_score(snapshot: MarketSnapshot, direction: str = "long", profile: int = 0) -> float:
    """Score raw explosive potential on TOP of the established filters.

    The pricing/volume/spread requirements stay exactly the same; this only
    changes WHO LEADS the ranking. Explosive moves are volume-led, so the
    volume surge carries the most weight, then price velocity, then pressure
    toward the day's extreme (high for longs, low for shorts), then liquidity
    (a tight spread means cleaner fills on a fast mover).
    When opening prices are known, the velocity component gives more weight
    to volume-supported, directional follow-through than to the opening gap.
    """
    volume_surge = min(snapshot.relative_volume / 15, 1.0)
    velocity = min(abs(snapshot.change_percent) / 30, 1.0)
    gap = snapshot.gap_percent
    from_open = snapshot.from_open_percent
    tape_signals = []
    if snapshot.overnight_change_ratio is not None:
        tape_signals.append(snapshot.overnight_change_ratio)
    if snapshot.extended_change_ratio is not None:
        tape_signals.append(snapshot.extended_change_ratio)
    if tape_signals:
        sign = -1 if direction == "short" else 1
        directional_tape = sum(sign * value for value in tape_signals) / len(tape_signals)
        tape_bonus = min(max(directional_tape / 30, -0.20), 0.20)
        velocity = min(max(velocity + tape_bonus, 0), 1)
    if gap is not None and from_open is not None:
        sign = -1 if direction == "short" else 1
        gap_velocity = min(max(sign * gap / 30, 0), 1)
        tape_velocity = min(max(sign * from_open / 30, -1), 1)
        if tape_velocity > 0:
            tape_velocity *= 0.5 + 0.5 * volume_surge
        velocity = max(0, 0.25 * gap_velocity + 0.75 * tape_velocity)
    if direction == "short":
        pressure = 1.0 - snapshot.range_position
    else:
        pressure = snapshot.range_position
    liquidity = 1.0 - min(snapshot.spread_percent / 5, 1.0)
    return round(
        sum(value * weight for value, weight in zip((volume_surge, velocity, pressure, liquidity), RANK_WEIGHTS[profile]))
        + selection_bonus(snapshot, direction),
        4,
    )


def selection_bonus(snapshot: MarketSnapshot, direction: str) -> float:
    """Each optional input can move ranking by at most 0.05; existing eligibility gates stay intact."""
    bonus = 0.0
    volume = snapshot.same_time_relative_volume
    strength = snapshot.market_relative_strength
    if volume is not None and isfinite(volume) and volume >= 0:
        bonus += 0.05 * max(-1, min(1, log2(max(volume, 0.5))))
    if strength is not None and isfinite(strength):
        bonus += 0.05 * max(-1, min(1, strength * (-1 if direction == "short" else 1) / 2))
    return bonus


# --- Pre-pop (accumulation) profile ---------------------------------------
# Catches stocks BEFORE the breakout: unusual volume building while price is
# still quiet and coiling near the day's low, rather than already spiked.

PREPOP_MIN_CHANGE_PERCENT = -2.0
PREPOP_MAX_CHANGE_PERCENT = 4.0
PREPOP_MIN_RELATIVE_VOLUME = 2.0
PREPOP_MAX_RANGE_POSITION = 0.55


def screen_prepop_candidates(
    snapshots: list[MarketSnapshot],
    config: BotConfig,
) -> list[RankedCandidate]:
    """Rank stocks showing quiet-accumulation signatures before a move."""
    candidates = [s for s in snapshots if _passes_prepop_filters(s, config)]
    ranked = [RankedCandidate(snapshot, _prepop_score(snapshot, config.selection_profile)) for snapshot in candidates]
    return sorted(ranked, key=lambda candidate: candidate.score, reverse=True)


def _passes_prepop_filters(snapshot: MarketSnapshot, config: BotConfig) -> bool:
    return (
        bool(snapshot.symbol.strip())
        and _aligned(snapshot, config)
        and config.accepts_price(snapshot.price)
        and PREPOP_MIN_CHANGE_PERCENT <= snapshot.change_percent <= PREPOP_MAX_CHANGE_PERCENT
        and snapshot.volume >= config.min_average_volume
        and snapshot.relative_volume >= PREPOP_MIN_RELATIVE_VOLUME
        and 0 < snapshot.bid <= snapshot.ask
        and (not snapshot.live_quote_available or config.accepts_spread(snapshot.spread_percent))
        and 0 <= snapshot.range_position <= PREPOP_MAX_RANGE_POSITION
    )


def _prepop_score(snapshot: MarketSnapshot, profile: int = 0) -> float:
    """Score quiet accumulation: relative volume is the star, tight coil helps."""
    volume = min(snapshot.relative_volume / 10, 1.0)
    # Coil: lower range position (nearer the low) is better for a pre-pop entry.
    coil = 1.0 - snapshot.range_position
    # Mild positive drift is a small plus; big pops are excluded by the filters.
    drift = min(max(snapshot.change_percent, 0.0) / PREPOP_MAX_CHANGE_PERCENT, 1.0)
    quote_penalty = 0.10 if not snapshot.live_quote_available else 0.0
    weights = ((0.50, 0.30, 0.20), (0.60, 0.25, 0.15), (0.40, 0.30, 0.30))[profile]
    return round(max(0.0, sum(value * weight for value, weight in zip((volume, coil, drift), weights)) - quote_penalty)
                 + selection_bonus(snapshot, "long"), 4)


def best_candidate(
    snapshots: list[MarketSnapshot],
    config: BotConfig,
) -> ProfiledCandidate | None:
    """Choose the higher-scoring candidate across momentum and pre-pop profiles."""
    momentum = screen_candidates(snapshots, config)
    prepop = screen_prepop_candidates(snapshots, config)

    top_momentum = momentum[0] if momentum else None
    top_prepop = prepop[0] if prepop else None

    if top_momentum is None and top_prepop is None:
        return None
    if top_momentum is None:
        return ProfiledCandidate(top_prepop, "prepop")
    if top_prepop is None:
        return ProfiledCandidate(top_momentum, "momentum")
    if top_momentum.score >= top_prepop.score:
        return ProfiledCandidate(top_momentum, "momentum")
    return ProfiledCandidate(top_prepop, "prepop")


# --- Fade (short) profile ---------------------------------------------------
# Overextended gainers rolling off their highs: popped big, then slid into the
# lower half of the day's range. Classic penny-stock fade setup.

FADE_MIN_CHANGE_PERCENT = 10.0
FADE_MAX_RANGE_POSITION = 0.4


def screen_fade_candidates(
    snapshots: list[MarketSnapshot],
    config: BotConfig,
) -> list[RankedCandidate]:
    """Rank overextended gainers that are fading off their highs (short setups)."""
    candidates = [s for s in snapshots if _passes_fade_filters(s, config)]
    ranked = [RankedCandidate(snapshot, _fade_score(snapshot, config.selection_profile)) for snapshot in candidates]
    return sorted(ranked, key=lambda candidate: candidate.score, reverse=True)


def _passes_fade_filters(snapshot: MarketSnapshot, config: BotConfig) -> bool:
    return (
        bool(snapshot.symbol.strip())
        and _aligned(snapshot, config, short=True)
        and (not config.timed_trailing_mode or snapshot.relative_volume >= config.min_relative_volume)
        and config.accepts_price(snapshot.price)
        and snapshot.change_percent >= FADE_MIN_CHANGE_PERCENT
        and snapshot.volume >= config.min_average_volume
        and 0 < snapshot.bid <= snapshot.ask
        and (not snapshot.live_quote_available or config.accepts_spread(snapshot.spread_percent))
        and 0 <= snapshot.range_position <= FADE_MAX_RANGE_POSITION
    )


def _fade_score(snapshot: MarketSnapshot, profile: int = 0) -> float:
    """Score the fade: big prior pop + deep slide, ranked by explosive downside."""
    pop = min(snapshot.change_percent / 50, 1.0)
    slide = 1.0 - snapshot.range_position
    fade_signature = (pop * 0.5) + (slide * 0.5)
    return round((fade_signature * 0.5) + (explosive_score(snapshot, "short", profile) * 0.5)
                 + selection_bonus(snapshot, "short") * 0.5, 4)


# --- Loser (bearish momentum) profile ----------------------------------------
# Mirror of momentum: stocks already sliding hard on heavy volume, hugging the
# day's low. With the grain this is a short; flipped, it's a contrarian bounce.

LOSER_MAX_RANGE_POSITION = 0.4


def screen_loser_candidates(
    snapshots: list[MarketSnapshot],
    config: BotConfig,
) -> list[RankedCandidate]:
    """Rank stocks sliding hard on volume near the day's low (bearish setups)."""
    candidates = [s for s in snapshots if _passes_loser_filters(s, config)]
    ranked = []
    for snapshot in candidates:
        score = explosive_score(snapshot, "short", config.selection_profile)
        if config.timed_trailing_mode and _loser_continuation(snapshot):
            score = round(score + 0.05, 4)
        ranked.append(RankedCandidate(snapshot, score))
    return sorted(ranked, key=lambda candidate: candidate.score, reverse=True)


def _passes_loser_filters(snapshot: MarketSnapshot, config: BotConfig) -> bool:
    maximum = config.momentum_max_change_percent if config.timed_trailing_mode else config.max_change_percent
    return (
        bool(snapshot.symbol.strip())
        and _aligned(snapshot, config, short=True)
        and config.accepts_price(snapshot.price)
        and snapshot.change_percent <= -config.min_change_percent
        and (-maximum <= snapshot.change_percent
             or config.timed_trailing_mode and _loser_continuation(snapshot))
        and snapshot.volume >= config.min_average_volume
        and snapshot.relative_volume >= config.min_relative_volume
        and 0 < snapshot.bid <= snapshot.ask
        and (not snapshot.live_quote_available or config.accepts_spread(snapshot.spread_percent))
        and 0 <= snapshot.range_position <= LOSER_MAX_RANGE_POSITION
    )


def _loser_score(snapshot: MarketSnapshot) -> float:
    """Loser ranking = explosive downside potential."""
    return explosive_score(snapshot, "short")
