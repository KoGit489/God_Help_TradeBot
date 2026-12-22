from dataclasses import dataclass, replace
from decimal import Decimal
from math import isfinite

from .peak import THRESHOLD_BOUNDS

# Ledger epoch for the regular-session main + fallback strategy. A ledger carrying any other
# label is archived and its win-rate reviews restarted once, so those loggers start from a clean slate.
STRATEGY_EPOCH = "dual-session-v4"
# Labels still found on recorded trades; Top Mover grading treats them like the current epoch.
EARLIER_EPOCHS = ("regular-v1", "regular-close-v2", "regular-peak-v3", "regular-trailing-v1", "regular-band-trailing-v2",
                  "regular-band-trailing-v3", "bracket-target-weakest-v1", "bracket-directional-v2", "dual-session-v3")
REGULAR_SCAN_LEAD_MINUTES = 30
BAND_MIN_PRICE = 1.0
BAND_MAX_PRICE = 20.0

# Exit settings the strategy lab may publish; a value is applied only inside these bounds
# (see research.lab_parameters). Everything else about the peak exit is fixed or per-tier adaptive.
LAB_BOUNDS: dict[str, tuple[float, float]] = {"peak_exit_score": (50.0, 80.0), "peak_min_run_percent": (1.0, 5.0)}
LAB_PARAMETERS = tuple(LAB_BOUNDS)
# Every setting that only shapes exits; selection studies ignore them.
PEAK_PARAMETERS = ("peak_reversal_percent", "peak_review_tolerance_percent", "peak_review_range_fraction",
                   "peak_exit_score", "peak_confirm_polls", "peak_min_run_percent", "peak_news_weight")


@dataclass(frozen=True)
class BotConfig:
    """Explicit guardrails for a single planned trade."""

    min_symbol_price: float = 1.0
    max_symbol_price: float = 20.0
    account_price_priority: bool = False
    highest_score_priority: bool = False
    full_account_allocation: bool = False
    research_enabled: bool = False
    selection_profile: int = 0
    confirmation_profile: int = 0
    risk_per_trade_usd: float = 25.0
    reward_multiple: float = 3.0
    max_position_value_usd: float = 500.0
    min_change_percent: float = 2.0
    max_change_percent: float = 40.0
    min_relative_volume: float = 2.0
    min_average_volume: int = 100_000
    max_spread_percent: float = 1.0
    paper_mode: bool = True
    # When > 0, deploy this fraction of the account's value per trade instead of
    # the fixed dollar caps. The stop distance then defines the dollar risk.
    position_pct_of_account: float = 0.0
    # Allow short entries on fade setups (requires a margin account).
    allow_shorts: bool = False
    # Bracket distances from the entry price (fixed percentages).
    stop_pct: float = 0.10
    target_pct: float = 0.30
    # Accuracy gates: require real signal data and tape-aligned entries.
    min_signals_present: int = 2
    require_trend_alignment: bool = True
    # Forced best-odds entry when nothing passes (keeps trading every session).
    allow_fallback: bool = True
    # No entries for this many minutes after the 9:30 open (widest spreads,
    # fakest moves live there).
    entry_cooldown_minutes: int = 15
    # Candidates must pass confirmation on two consecutive polls before entry.
    require_double_confirmation: bool = True
    # Coil-not-spike: momentum entries already up more than this are too late.
    momentum_max_change_percent: float = 20.0
    # Limit entries are canceled and repriced after this many polls.
    entry_limit_spread_fraction: float = 0.25
    entry_chase_polls: int = 2
    # Exit watchdog: an unfilled exit order is chased aggressively after this
    # many polls — a submitted exit is a promise, not a hope.
    exit_chase_polls: int = 2
    # Pre-pop candidates are early by definition: one confirmation pass suffices.
    prepop_fast_trigger: bool = True
    # Paradox fallback: low-conviction fallback reads get traded the OPPOSITE
    # way (bullish survivor -> short it, bearish survivor -> buy it). Genuine
    # gate-passers always go with the grain.
    paradox_fallback: bool = True
    # Legacy delay. The installed regular-session strategy gives main first look without a clock delay.
    fallback_after_minutes: int = 60
    # Paradox tape guard: never fade a read the tape is actively confirming —
    # paradox shorts stand down on an up tape, paradox longs on a down tape.
    paradox_trend_guard: bool = True
    # Rows used from each non-paginated ranking (API maximum 200), and
    # maximum deep confirmations per poll cycle.
    screener_list_limit: int = 200
    max_confirmations_per_cycle: int = 5
    # Self-study cadence: every N recorded trading days, grade the strategy and
    # target at least this many winning days in the window.
    study_interval_days: int = 5
    study_target_winning_days: int = 4
    study_auto_improve: bool = True
    trade_review_enabled: bool = True
    daily_peak_mode: bool = False  # Compatibility name for the regular-session strategy.
    timed_trailing_mode: bool = False  # Persisted compatibility key for the opening bracket strategy.
    native_stop_orders: bool = False
    # Regular-session cap per Eastern market day, main and fallback combined; 0 disables the cap.
    max_trades_per_day: int = 1
    # Peak exit (peak.py). reversal_percent scales the retracement signal when no bar data exists;
    # tolerance and range fraction define how close to the day's extreme an exit must be to score as the peak.
    peak_reversal_percent: float = 1.0
    peak_review_tolerance_percent: float = 1.0
    peak_review_range_fraction: float = 0.20
    # Score (0-100) a moment must reach, consecutive 5-second polls that must agree, the smallest run from entry
    # (percent) that arms the detector, and how far news may sway it (0 turns news off, 1.5 is the cap).
    peak_exit_score: float = 62.0
    peak_confirm_polls: int = 2
    peak_min_run_percent: float = 3.0
    peak_news_weight: float = 1.0
    max_limit_slippage_percent: float = 0.5
    # The pre-open scan starts this many minutes before the 9:30 open; orders wait for the open.
    scan_lead_minutes: int = REGULAR_SCAN_LEAD_MINUTES
    # Fallback quality gate: deliberately loose so a trade happens every session.
    fallback_max_spread_percent: float = 5.0
    spread_cap_enabled: bool = True

    # A=0 is the original ranking. Only the paper execution controller can
    # activate a validated challenger. JSON strings keep frozen configs hashable.
    main_ranking: int = 0
    fallback_ranking: int = 0
    main_rank_model: str = ""
    fallback_rank_model: str = ""

    def accepts_price(self, price: float) -> bool:
        return isfinite(price) and price > 0 and (
            self.account_price_priority or self.min_symbol_price <= price <= self.max_symbol_price
        )

    def accepts_spread(self, spread_percent: float | Decimal, maximum: float | None = None) -> bool:
        return isfinite(spread_percent) and spread_percent >= 0 and (
            not self.spread_cap_enabled or spread_percent <= (self.max_spread_percent if maximum is None else maximum)
        )

    def __post_init__(self) -> None:
        for arm, model in ((self.main_ranking, self.main_rank_model), (self.fallback_ranking, self.fallback_rank_model)):
            if (type(arm) is not int or arm not in range(9) or type(model) is not str
                    or model and arm not in (3, 5, 6, 7, 8) or arm and self.paper_mode is not True):
                raise ValueError("invalid paper ranking")
        if any(type(value) is not int or not 0 <= value <= 2
               for value in (self.selection_profile, self.confirmation_profile)):
            raise ValueError("signal profiles must be integers from 0 to 2")
        if type(self.spread_cap_enabled) is not bool:
            raise ValueError("spread_cap_enabled must be a boolean")
        for value in (self.peak_reversal_percent, self.peak_review_tolerance_percent,
                      self.max_limit_slippage_percent):
            if not isfinite(value) or not 0 < value <= 5:
                raise ValueError("peak and limit percentages must be finite and within (0, 5]")
        if self.min_symbol_price <= 0:
            raise ValueError("min_symbol_price must be positive")
        if self.max_symbol_price < self.min_symbol_price:
            raise ValueError("max_symbol_price must be >= min_symbol_price")
        if self.risk_per_trade_usd <= 0:
            raise ValueError("risk_per_trade_usd must be positive")
        if self.reward_multiple < 1:
            raise ValueError("reward_multiple must be at least 1")
        if self.max_position_value_usd <= 0:
            raise ValueError("max_position_value_usd must be positive")
        if self.max_change_percent < self.min_change_percent:
            raise ValueError("change percent bounds are invalid")
        if self.min_relative_volume <= 0:
            raise ValueError("min_relative_volume must be positive")
        if self.min_average_volume <= 0:
            raise ValueError("min_average_volume must be positive")
        if self.max_spread_percent <= 0:
            raise ValueError("max_spread_percent must be positive")
        if not 0.0 <= self.position_pct_of_account <= 1.0:
            raise ValueError("position_pct_of_account must be between 0 and 1")
        if self.momentum_max_change_percent < self.min_change_percent:
            raise ValueError("momentum_max_change_percent must be >= min_change_percent")
        if not 0.0 <= self.entry_limit_spread_fraction <= 1.0:
            raise ValueError("entry_limit_spread_fraction must be between 0 and 1")
        if self.entry_chase_polls < 0:
            raise ValueError("entry_chase_polls cannot be negative")
        if self.exit_chase_polls < 1:
            raise ValueError("exit_chase_polls must be at least 1")
        if self.fallback_after_minutes < 0:
            raise ValueError("fallback_after_minutes cannot be negative")
        if not 1 <= self.screener_list_limit <= 200:
            raise ValueError("screener_list_limit must be between 1 and the API maximum of 200")
        if self.max_confirmations_per_cycle < 1:
            raise ValueError("max_confirmations_per_cycle must be at least 1")
        if not 0.0 < self.stop_pct < 1.0:
            raise ValueError("stop_pct must be between 0 and 1")
        if not 0.0 < self.target_pct < 1.0:
            raise ValueError("target_pct must be between 0 and 1")
        if self.min_signals_present < 0 or self.min_signals_present > 5:
            raise ValueError("min_signals_present must be between 0 and 5")
        if self.entry_cooldown_minutes < 0:
            raise ValueError("entry_cooldown_minutes cannot be negative")
        if self.max_trades_per_day < 0:
            raise ValueError("max_trades_per_day cannot be negative")
        if not 0 <= self.scan_lead_minutes <= 30:
            raise ValueError("scan_lead_minutes must be between 0 and 30")
        if not isfinite(self.peak_review_range_fraction) or not 0 <= self.peak_review_range_fraction <= 0.5:
            raise ValueError("peak_review_range_fraction must be between 0 and 0.5")
        if not isfinite(self.peak_exit_score) or not THRESHOLD_BOUNDS[0] <= self.peak_exit_score <= THRESHOLD_BOUNDS[1]:
            raise ValueError(f"peak_exit_score must be between {THRESHOLD_BOUNDS[0]:g} and {THRESHOLD_BOUNDS[1]:g}")
        if type(self.peak_confirm_polls) is not int or not 1 <= self.peak_confirm_polls <= 6:
            raise ValueError("peak_confirm_polls must be an integer between 1 and 6")
        if not isfinite(self.peak_min_run_percent) or not 0.3 <= self.peak_min_run_percent <= 10:
            raise ValueError("peak_min_run_percent must be between 0.3 and 10")
        if not isfinite(self.peak_news_weight) or not 0 <= self.peak_news_weight <= 1.5:
            raise ValueError("peak_news_weight must be between 0 and 1.5")
        if not isfinite(self.fallback_max_spread_percent) or self.fallback_max_spread_percent <= 0:
            raise ValueError("fallback_max_spread_percent must be positive")
        if self.study_interval_days < 1:
            raise ValueError("study_interval_days must be at least 1")
        if self.study_target_winning_days < 1:
            raise ValueError("study_target_winning_days must be at least 1")
        if self.timed_trailing_mode and not self.daily_peak_mode:
            raise ValueError("opening bracket mode requires the regular-session strategy")


def regular_session_strategy(config: BotConfig) -> BotConfig:
    """Pin the regular-session contract, even when upgrading an older VPS configuration.

    Opening picks require measured range for a +30% move. After 15 minutes the
    fallback competes on smaller long and short moves. Both use the full available
    budget, native brackets per priced chunk and a closing-minute liquidation.
    """
    return replace(config, daily_peak_mode=True, timed_trailing_mode=True,
                   scan_lead_minutes=REGULAR_SCAN_LEAD_MINUTES, fallback_after_minutes=15, account_price_priority=False,
                   min_symbol_price=BAND_MIN_PRICE, max_symbol_price=BAND_MAX_PRICE,
                   max_spread_percent=5.0, fallback_max_spread_percent=5.0, spread_cap_enabled=False,
                   highest_score_priority=True, full_account_allocation=True, position_pct_of_account=1.0,
                   allow_shorts=True, allow_fallback=True, paradox_fallback=False, stop_pct=0.10, target_pct=0.30,
                   native_stop_orders=True,
                   trade_review_enabled=True, research_enabled=True, max_trades_per_day=1)
