"""Monitoring loop that watches open positions and manages bracket exits.

The loop stays broker-agnostic through the BrokerAdapter contract. It polls quotes,
exits positions at their planned target or stop, and can enter the top-ranked
screened candidate with an OCO-style bracket when the market is open.
"""

from __future__ import annotations

import dataclasses
import logging
import multiprocessing
import re
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from typing import Any, Callable, Iterator

from .broker import (WEBULL_STATUS_MAP, BrokerAdapter, CoverCheckFailed, WebullSandboxBroker,
                     is_placement_throttle, is_rate_limit_error, is_service_unavailable_error, webull_error_code)
from .config import BotConfig
from .placement import PlacementCooldown, retry_delay
from .exits import MAX_QUOTE_AGE_SECONDS, allocation_boundary, exit_fractions
from .fallback import FallbackEngine, FallbackPick, phase
from .confirm import confirm_candidate, confirm_candidate_bearish
from .paper import STOP_LOSS_LEG, TAKE_PROFIT_LEG, OrderSide, OrderStatus, OrderType, PaperOrder, Position, Quote
from .peak import BookSample, NewsSignal, PeakBar, PeakParams, PeakTracker, vwap_since
from .risk import (MARKET_ORDER_HEADROOM, MAX_ORDER_QUANTITY, MAX_SHARE_REDUCTIONS, OPENING_CHUNK_LIMIT, TradePlan,
                   affordable_buy_limit, buffered_limit_price, build_short_plan, build_trade_plan, exit_limit_price)
from .schedule import (
    EASTERN,
    OPENING_WINDOW,
    TradingSession,
    equity_order_session,
    get_trading_session,
    entry_window_open,
    fallback_entry,
    opening_entry,
    opening_scan,
    order_window_open,
    scan_window_open,
    trading_period_day,
)
from .screen import (
    FALLBACK_MIN_VOLUME,
    MarketSnapshot,
    ProfiledCandidate,
    RankedCandidate,
    best_candidate,
    fallback_read_score,
    rank_opening_profiles,
    reach_ready,
    screen_candidates,
    screen_fade_candidates,
    screen_loser_candidates,
    screen_prepop_candidates,
)


@dataclass(frozen=True)
class ExitPlan:
    """Price levels and sizing that define one position's exit bracket."""

    symbol: str
    quantity: int
    target_price: Decimal
    stop_price: Decimal
    direction: str = "long"
    liquidation_requested: bool = False
    opened_day: str | None = None
    # Readable for recovery of earlier ledger/state versions.
    overnight_hold: bool = False
    exit_trigger: str | None = None
    exit_requested_at: str | None = None
    trailing_active: bool = False
    trailing_extreme: Decimal | None = None


@dataclass(frozen=True)
class LoopEvent:
    """One notable action taken during a poll cycle."""

    kind: str
    symbol: str
    detail: str


@dataclass
class LoopSummary:
    """Aggregate result of a monitoring run."""

    polls: int = 0
    events: list[LoopEvent] = field(default_factory=list)
    positions_seen: dict[str, Position] = field(default_factory=dict)
    entries: list[PaperOrder] = field(default_factory=list)
    exits: list[PaperOrder] = field(default_factory=list)


class _AccountReadUnavailable(RuntimeError):
    pass


class _EntryPricingUnavailable(ValueError):
    pass


class _ExitReconciliationPending(ValueError):
    pass


class _ExitPricingUnavailable(ValueError):
    pass


# Exits that must get out regardless of price discipline: a stop, a failed protection or a broker stop fill
# is already a loss in progress, so these start with the wider collar. A peak or closing-minute exit is
# discretionary and starts tight.
FORCED_EXIT_TRIGGERS = frozenset({"stop_loss_order", "protection_failure_exit", "broker_stop_exit"})
# Peak-exit data cadence: one minute-bar refresh per symbol at most every 20 s; a failed refresh waits a
# minute before another try, because the peak signal is optional and must never feed the global backoff.
PEAK_BAR_REFRESH_SECONDS = 20.0
PEAK_BAR_BACKOFF_SECONDS = 60.0
PEAK_WATCH_LOG_SECONDS = 60.0
# Hourly retries of the peak review for trades whose bars were not yet available at the close.
PEAK_REVIEW_RETRY_SECONDS = 3600.0
PEAK_REVIEWS_PER_PASS = 4
# A regular-hours limit exit the broker definitely rejected is retried after this cool-down (the broker stop is
# restored meanwhile) instead of staying blocked until the session changes, which would also block the closing exit.
EXIT_BLOCK_RETRY_SECONDS = 120.0


# Weakest-read fallback candidates examined per cycle (each costs a live quote and tape read).
FALLBACK_EXAMINE_LIMIT = 12
# The fallback pool is deliberately loose: a small volume floor that each missed review raises one step.
FALLBACK_VOLUME_STEP = 25_000
FALLBACK_RELATIVE_VOLUME_STEP = 0.25
# Rejected entries retried within one cycle (for example "not easy to borrow") before waiting a poll.
ENTRY_ATTEMPTS_PER_CYCLE = 3
# Duplicate-detail stop rejections retried with a distinct quantity before the emergency exit.
PROTECTION_DUPLICATE_RETRIES = 3
# A broker leg still working this long after its cancellation request is asked again.
CANCEL_RESEND_SECONDS = 10.0


def _subscribe_sandbox_events(api_key: str, api_secret: str, account_id: str, wake: Any) -> None:
    from webull.trade.events.types import EVENT_TYPE_ORDER, ORDER_STATUS_CHANGED
    from webull.trade.trade_events_client import TradeEventsClient

    client = TradeEventsClient(api_key, api_secret, "us", host="events-api.sandbox.webull.com")

    def notify(event_type, subscribe_type, payload, raw_message):
        if event_type == EVENT_TYPE_ORDER and subscribe_type == ORDER_STATUS_CHANGED:
            wake.set()

    client.on_events_message = notify
    try:
        client.do_subscribe([account_id])
    except Exception as exc:
        logging.getLogger(__name__).warning("[order_events_offline] %s; polling continues", type(exc).__name__)


class MonitorLoop:
    """Poll-driven position monitor and bracket-exit manager."""

    def __init__(
        self,
        broker: BrokerAdapter,
        config: BotConfig | None = None,
        *,
        exit_plans: dict[str, ExitPlan] | None = None,
        snapshot_provider: Callable[[], list[MarketSnapshot]] | None = None,
        confirmation: Callable[[str], Any] | None = None,
        min_confirmation_score: float = 0.5,
        now_provider: Callable[[], "datetime"] | None = None,
        poll_seconds: float = 5.0,
        max_polls: int | None = None,
        allow_entries: bool = False,
        use_events: bool = False,
        state_store: Any | None = None,
        flatten_before_close: bool = True,
        max_consecutive_errors: int = 5,
        error_backoff_seconds: float = 30.0,
        allow_shorts: bool | None = None,
        recorder: Any | None = None,
        performance_store: Any | None = None,
        mover_archive: Any | None = None,
    ) -> None:
        self.broker = broker
        self.config = config or BotConfig()
        if self.config.daily_peak_mode:
            self.config = dataclasses.replace(self.config, stop_pct=0.10)
        self.exit_plans = dict(exit_plans or {})
        self.snapshot_provider = snapshot_provider
        self.confirmation = confirmation
        self.min_confirmation_score = min_confirmation_score
        self._now = now_provider or _default_now
        self.poll_seconds = poll_seconds
        self.max_polls = max_polls
        self.allow_entries = allow_entries
        self.use_events = use_events
        self.state_store = state_store
        self.flatten_before_close = flatten_before_close or self.config.daily_peak_mode
        self.max_consecutive_errors = max_consecutive_errors
        self.error_backoff_seconds = error_backoff_seconds
        self.allow_shorts = self.config.allow_shorts if allow_shorts is None else allow_shorts
        self.recorder = recorder
        from .market_context import Tracker, load_sectors
        self._market_history = Tracker()
        self._market_context = {}
        from .selection_review import Review
        self._quality = Review()
        self._quality_scan = {}
        self._scan_observed: datetime | None = None
        self._sectors = load_sectors(recorder.data_dir) if getattr(recorder, "data_dir", None) else {}
        from .excursions import CampaignPaths
        self.campaign_paths = CampaignPaths() if self.config.timed_trailing_mode else None
        self._contenders = {}
        self._prepared_contenders = {}
        self._contest_tier = "main"
        self.ranking_decisions: list[tuple[str, str, int, str, str]] = []
        self.performance_store = performance_store
        # Day-by-day archive of final Top Gainer/Loser lists for the top-mover reviews.
        self.mover_archive = mover_archive
        self._mover_review_at: float | None = None
        self._market_news_at: float | None = None
        self._market_tape_value: str | None = None
        self._market_tape_at: float | None = None
        self._tape_check = False
        if self.config.full_account_allocation and performance_store is None:
            raise ValueError("full-account allocation requires a persistent execution ledger")
        self._base_config = self.config
        self._base_confirmation_score = min_confirmation_score
        self._events_process = None
        self._order_wake = None
        self._market_news: Any | None = None
        self._consecutive_errors = 0
        self._rate_limit_backoff_active = False
        self._service_unavailable_backoff_active = False
        self._service_unavailable_attempts = 0
        self._account_recovery_required = False
        self._account_disputed = False
        self._next_active_audit = 0.0
        self._resolve_after = 0.0
        self._exchange_calendar_refresh_at = 0.0
        # Symbols whose exit was rejected for the current session; retried when the session changes.
        self._exit_blocked: dict[str, str] = {}
        self._exit_blocked_at: dict[str, float] = {}
        self._exit_retry: dict[str, tuple[float, int]] = {}
        self._cancel_requested: set[int] = set()
        self._exit_alert_at: dict[str, float] = {}
        self._allocation_wait_report: tuple[str, float] | None = None
        # Symbols already flattened at today's cutoff; prevents duplicate sells
        # while the first market order is still settling.
        self._flattened: set[str] = set()
        self._flattened_date: Any | None = None
        # Candidates whose entry was rejected today (e.g. platform limits); the
        # loop moves to the next candidate instead of retrying the same one.
        self._entry_blocked: set[str] = set()
        self._entry_blocked_date: Any | None = None
        self._daily_limit_reported: Any | None = None
        # Symbol with an entry order in flight (submitted but not yet visible as
        # a position); prevents double-entering during the settlement gap.
        self._pending_entry: str | None = None
        # Outstanding entry awaiting a terminal status; canceled at cutoff.
        self._pending_limit: dict[str, Any] | None = None
        # Live quote captured by the pre-entry quote and spread checks.
        self._entry_quote: Quote | None = None
        self._selection_budget: Decimal | None = None
        # Order bookkeeping for outcome logging: entry/exit orders we submitted,
        # fills already logged, and entry fill prices for P&L math.
        self._entry_order_ids: set[int] = set()
        self._exit_order_ids: set[int] = set()
        self._protection_order_ids: set[int] = set()
        self._protected_symbols: set[str] = set()
        self._placement = PlacementCooldown(performance_store if self.config.timed_trailing_mode else None)
        self._protection_gaps: dict[str, tuple[float, float, int]] = {}
        self._unguarded_levels: dict[str, tuple[Decimal, Decimal]] = {}
        self._account_retry_at = 0.0
        self._awaiting_confirmation: dict[str, float] = {}
        self._protection_warning_day: date | None = None
        # Duplicate-detail stop rejections per symbol; Webull refuses an exact copy of a working
        # order, so stop chunks at one price must each carry a distinct quantity.
        self._protection_duplicates: dict[str, int] = {}
        # Symbols whose every share has a working broker take-profit leg; the rest get the software target.
        self._target_symbols: set[str] = set()
        # (day, symbol) whose take-profit/stop-loss bracket Webull definitely refused: plain stop plus software target.
        self._bracket_blocked: set[tuple[date, str]] = set()
        # When each non-blocking leg cancellation was last sent; a leg still working after a while is asked again.
        self._cancel_sent_at: dict[int, float] = {}
        self._logged_fills: set[int] = set()
        self._entry_fills: dict[str, Decimal] = {}
        # Exit orders in flight per symbol; one at a time, fill-verified, and
        # chased aggressively by the watchdog when the market won't take them.
        self._pending_exits: dict[str, dict[str, Any]] = {}
        self._filled_exits_pending_reconcile: set[str] = set()
        # Startup alarm fires once per run when a position exists at boot.
        self._startup_positions_checked = False
        # Consecutive confirmation passes per symbol/direction for double
        # confirmation; entries need two in a row when the config requires it.
        self._confirmed_last_poll: set[tuple[str, str]] = set()
        self._confirmed_this_poll: set[tuple[str, str]] = set()
        self._selection_session: date | None = None
        # An interrupted main pass keeps identities, never quotes or tradable picks.
        # True = ruled out in this pass; False = still needs a confirmation.
        self._main_review: dict[tuple[str, str], bool] = {}
        self._fallback_engine = FallbackEngine()
        self._selected_fallback: FallbackPick | None = None
        self._entry_signals: dict | None = None
        self._fallback_scan_day = performance_store.data.get("fallback_scan_day") if performance_store else None
        self._scan_started_preopen = False
        # Deep confirmations spent this cycle; wide nets stay within budget.
        self._confirm_budget_used = 0
        self._discovery_cache: list[MarketSnapshot] = []
        self._discovery_at: float | None = None
        self._discovery_window: tuple[date, str] | None = None
        self._discovery_offset = 0
        self._next_recording_warning = 0.0
        self._fallback_quote_offset = 0
        self._fallback_roster: tuple[tuple[str, str], ...] = ()
        self._limit_only: set[tuple[str, str, date]] = set()
        # The pre-open pick armed for the 9:30 open, so the log shows it once.
        self._armed_pick: tuple[date, str, str] | None = None
        self._opening_pick: tuple[datetime, ProfiledCandidate, list[MarketSnapshot]] | None = None
        self._shadow_scan_at: datetime | None = None
        self._held_quotes: dict[str, Quote] = {}
        self._chunk_limits: dict[tuple[date, str], int] = {}
        self._reduced_entries: set[tuple[date, str, OrderSide]] = set()
        self._decision_books: dict[str, Quote] | None = None
        self._decision_stages: list[dict] = []
        self._primed_stages: list[tuple[datetime, dict]] = []
        self._entry_choice: dict | None = None
        self._entry_sizing: dict | None = None
        self._decision_checks: dict[str, str] = {}
        self._cohort_trends: dict[str, str | None] = {}
        self._decision_time: datetime | None = None
        self._decision_entry: PaperOrder | None = None
        self._borrow_denied: set[str] = set()
        self._rejected_sizes: dict[str, int] = {}
        self._rate_limit_attempts = 0
        # Optional news evidence for peak exits (a PeakNewsService); None means neutral news.
        self.peak_news: Any | None = None
        self.peak_context: Any | None = None
        self._peak_inputs: dict[str, dict[str, Any]] = {}
        # Per-position peak-detector state: tracker, recent book samples, cached minute bars.
        self._peak_trackers: dict[str, PeakTracker] = {}
        self._peak_books: dict[str, deque[BookSample]] = {}
        self._peak_bars: dict[str, tuple[float, list[PeakBar]]] = {}
        self._peak_bar_backoff: dict[str, float] = {}
        self._peak_log_at: dict[str, float] = {}
        self._peak_review_at: float | None = None
        self._peak_review_offset = 0
        if self.config.daily_peak_mode and isinstance(self.broker, WebullSandboxBroker):
            self.broker.daily_peak_mode = True
            self.broker.opening_strategy = self.config.timed_trailing_mode

        # Restore persisted exit plans so a restart never strands a position.
        if self.state_store is not None and not self.exit_plans:
            self.exit_plans = dict(self.state_store.load())
        if self.performance_store is not None:
            if self.config.daily_peak_mode:
                self.performance_store.start_daily_reviews(self._now())
            self.config = self.performance_store.effective_config(self._base_config)
            self.min_confirmation_score = max(
                self._base_confirmation_score,
                self.performance_store.data["adaptive"].get("min_confirmation_score", 0),
                self.performance_store.data.get("loss_adaptive", {}).get("min_confirmation_score", 0),
            )
            for symbol, trade in self.performance_store.data["active"].items():
                self._entry_fills[symbol] = Decimal(trade["entry_notional"]) / trade["entry_quantity"]
                remaining = trade["entry_quantity"] - trade["exit_quantity"]
                if symbol not in self.exit_plans and remaining > 0:
                    self.exit_plans[symbol] = self._fill_exit_plan(symbol, self._entry_fills[symbol], remaining, trade["direction"],
                                                                   overnight_hold=trade.get("overnight_hold") is True)
                    self._persist_plans()
                if self.config.daily_peak_mode and symbol in self.exit_plans:
                    from datetime import datetime
                    if self._paper_journal() and remaining > 0:
                        # A priced fill and its derived exit plan live in different files.
                        # Rebuild the latter from the authoritative account generation,
                        # retaining an irreversible exit latch even after a torn restart.
                        saved = self.exit_plans[symbol]
                        exiting = any(record["symbol"] == symbol and record["role"] == "EXIT"
                                      for record in self.performance_store.data["orders"].values())
                        triggered = trade.get("exit_trigger") or saved.exit_trigger
                        rebuilt = self._fill_exit_plan(
                            symbol, self._entry_fills[symbol], remaining, trade["direction"],
                            liquidation_requested=bool(saved.liquidation_requested or exiting or triggered))
                        self.exit_plans[symbol] = dataclasses.replace(
                            rebuilt, exit_trigger=triggered, exit_requested_at=saved.exit_requested_at)
                    self.exit_plans[symbol] = dataclasses.replace(
                        self.exit_plans[symbol],
                        opened_day=trade.get("submitted_session") or trading_period_day(datetime.fromisoformat(trade["opened_at"])).isoformat(),
                        overnight_hold=trade.get("overnight_hold") is True and trade["direction"] == "long",
                    )
                    has_protection = any(
                        order["symbol"] == symbol and order["role"] == "PROTECTION"
                        for order in self.performance_store.data["orders"].values()
                    )
                    # A priced partial exit can reach the ledger just before
                    # a crash, after the last working leg has disappeared.
                    if trade["exit_quantity"] and (has_protection or (self.config.timed_trailing_mode and remaining > 0)):
                        trigger = (trade.get("exit_trigger") or self.exit_plans[symbol].exit_trigger
                                   or ("broker_stop_exit" if has_protection else "latched_exit"))
                        self.exit_plans[symbol] = dataclasses.replace(
                            self.exit_plans[symbol], liquidation_requested=True, exit_trigger=trigger)
                        self.performance_store.note_exit_trigger(symbol, trigger, "restored after a restart")
                    self._persist_plans()
            for client_id, record in self.performance_store.data["orders"].items():
                restore_order = getattr(self.broker, "restore_tracked_order", None)
                if not callable(restore_order):
                    raise RuntimeError("broker cannot restore persisted orders; reconciliation required")
                order = restore_order(client_id, record)
                if not isinstance(order, PaperOrder):
                    raise RuntimeError("broker returned an invalid restored order; reconciliation required")
                if record.get("cancel_requested") is True:
                    self._cancel_requested.add(order.order_id)
                    if record["role"] == "PROTECTION":
                        self._cancel_sent_at[order.order_id] = 0.0  # asked before the restart; ask again
                checkpoint = self.performance_store.data["fills"].get(client_id)
                if checkpoint is not None and checkpoint["quantity"]:
                    order.filled_quantity = checkpoint["quantity"]
                    order.fill_price = Decimal(checkpoint["notional"]) / checkpoint["quantity"]
                self._watch_order(order, record)

    def _watch_order(self, order, record):
        if record["role"] == "ENTRY":
            self._entry_order_ids.add(order.order_id)
            self._pending_entry = order.symbol
            self._pending_limit = {"order_id": order.order_id, "symbol": order.symbol, "side": order.side,
                                   "quantity": order.quantity, "polls": 0,
                                   "anchor": Decimal(record["chase_anchor"]) if record.get("chase_anchor") else order.limit_price}
        elif record["role"] == "PROTECTION":
            self._protection_order_ids.add(order.order_id)
            self._exit_order_ids.add(order.order_id)
        else:
            self._exit_order_ids.add(order.order_id)
            self._pending_exits[order.symbol] = {"order_id": order.order_id, "side": order.side,
                                                "quantity": order.quantity, "polls": 0}

    def run_once(self, summary: LoopSummary | None = None) -> LoopSummary:
        """Run one poll cycle; returns the cumulative summary.

        A single cycle failure is logged and the loop keeps running (resilience).
        """
        summary = summary or LoopSummary()
        summary.polls += 1
        self._confirmed_last_poll, self._confirmed_this_poll = self._confirmed_this_poll, set()
        try:
            if self._account_retry_at and self._now().timestamp() < self._account_retry_at:
                self._observe_during_read_pause(summary)
                return summary
            self._account_retry_at = 0.0
            if self._account_recovery_required:
                self._verify_account_recovery()
                summary.events.append(LoopEvent(
                    "account_recovered", "account",
                    "remote orders and positions verified; normal polling resumes",
                ))
            self._run_cycle(summary)
            self._consecutive_errors = 0
            self._rate_limit_attempts = 0
            self._rate_limit_backoff_active = False
            self._service_unavailable_backoff_active = False
            self._service_unavailable_attempts = 0
            self.error_backoff_seconds = 30.0
        except Exception as exc:
            if isinstance(exc, _AccountReadUnavailable):
                self._account_recovery_required = True
                self._consecutive_errors = 0
                self._rate_limit_backoff_active = False
                self._service_unavailable_backoff_active = True
                self._service_unavailable_attempts += 1
                self.error_backoff_seconds = min(300.0, 30.0 * 2 ** min(self._service_unavailable_attempts - 1, 4))
                summary.events.append(LoopEvent(
                    "service_unavailable_backoff", "account",
                    f"Webull account verification unavailable; retrying after {self.error_backoff_seconds:.0f}s; "
                    "orders and positions must be verified before trading resumes",
                ))
                self._start_read_pause(summary)
                return summary
            if is_rate_limit_error(exc):
                self._consecutive_errors = 0
                self._rate_limit_backoff_active = True
                self._service_unavailable_backoff_active = False
                self.error_backoff_seconds = 300.0
                if self.config.timed_trailing_mode:
                    self._rate_limit_attempts += 1
                    self.error_backoff_seconds = retry_delay(exc, self._rate_limit_attempts, self._now())
                summary.events.append(LoopEvent(
                    "rate_limit_backoff", "account",
                    f"Webull rate limit ({webull_error_code(exc)}); retrying after {self.error_backoff_seconds:.0f}s",
                ))
                self._start_read_pause(summary)
                return summary
            if self._paper_journal() and self.performance_store.data.get("submission_uncertain"):
                # A lost write needs prompt *read-only* checks, not the generic
                # 30-second poll sleep. Explicit broker delays still win above.
                self._consecutive_errors = 0
                summary.events.append(LoopEvent("order_submission_uncertain", "account",
                                                f"read-only recovery pending ({type(exc).__name__})"))
                self._deadline_warning(5, summary)
                return summary
            self._consecutive_errors += 1
            summary.events.append(
                LoopEvent("error", "loop", f"{type(exc).__name__}: {exc} (x{self._consecutive_errors})")
            )
        return summary

    def _account_read(self, operation: Callable[[], Any]) -> Any:
        try:
            return operation()
        except Exception as error:
            if is_service_unavailable_error(error):
                raise _AccountReadUnavailable() from error
            raise

    def _verify_account_recovery(self) -> None:
        if self.performance_store is not None:
            self._account_read(lambda: self.broker.assert_no_remote_open_orders(
                allowed_client_order_ids=self.performance_store.recovery_ids
            ))
        else:
            self._account_read(self.broker.assert_no_remote_open_orders)
        self._account_read(self.broker.get_positions)
        self._account_recovery_required = False

    def _maybe_refresh_exchange_calendar(self, summary: LoopSummary) -> None:
        if not isinstance(self.broker, WebullSandboxBroker) or self.broker.session is None:
            return
        if not getattr(getattr(self.broker, "config", None), "api_key", None):
            return
        now = time.monotonic()
        if now - self._exchange_calendar_refresh_at < 3600:
            return
        self._exchange_calendar_refresh_at = now
        from .news import fetch_exchange_closure_notices
        from .schedule import apply_verified_closure_update

        notices = fetch_exchange_closure_notices()
        closed = set()
        early = {}
        today = self._now().date()
        for notice in notices:
            if not today - timedelta(days=1) <= notice.closed_date <= today + timedelta(days=365):
                continue
            if notice.early_close is None:
                closed.add(notice.closed_date)
            else:
                early[notice.closed_date] = notice.early_close
        if closed or early:
            applied = apply_verified_closure_update(closed, early)
            summary.events.append(LoopEvent(
                "exchange_calendar_update", "market",
                f"verified closure overrides persisted; entries={applied}",
            ))

    @property
    def protection_urgent(self) -> bool:
        return self._placement.blocked or bool(self._protection_gaps or self._account_retry_at or self._account_disputed
                                                or self.performance_store and self.performance_store.data.get("submission_uncertain"))

    def _deadline_warning(self, delay, summary):
        if not self.config.timed_trailing_mode:
            return
        now = self._now().astimezone(EASTERN)
        session = get_trading_session(now.date())
        if session and now < session.market_close and now + timedelta(seconds=delay) >= session.exit_time:
            summary.events.append(LoopEvent("closing_deadline_risk", "account",
                                            f"broker delay reaches closing window {session.exit_time.isoformat()}"))

    def _start_read_pause(self, summary: LoopSummary) -> None:
        if self.config.timed_trailing_mode and self.performance_store and self.performance_store.data["active"]:
            self._account_retry_at = self._now().timestamp() + self.error_backoff_seconds
            self._deadline_warning(self.error_backoff_seconds, summary)
            self._observe_during_read_pause(summary)

    def _observe_during_read_pause(self, summary: LoopSummary) -> None:
        """Only latch software exits. No account calls or cancellations based on stale holdings."""
        if not self._core_session_open():
            return
        for symbol, trade in self.performance_store.data["active"].items():
            plan = self.exit_plans.get(symbol)
            remaining = trade["entry_quantity"] - trade["exit_quantity"]
            if not plan or remaining <= 0 or plan.liquidation_requested or symbol in self._pending_exits:
                continue
            if symbol in self._protected_symbols and symbol in self._target_symbols:
                continue
            if symbol in self._protection_gaps:
                self._protection_gap(symbol, self._protection_gaps[symbol][2], summary, "account verification pending")
            try:
                quote = self.broker.get_latest_quote(symbol)
            except Exception as error:
                summary.events.append(LoopEvent("held_quote_gap", symbol, _error_summary(error)))
                continue
            if quote is not None:
                self._record_quotes([quote])
                basis = Decimal(trade["entry_notional"]) / trade["entry_quantity"]
                position = Position(-remaining if trade["direction"] == "short" else remaining, basis)
                self._maybe_stop_exit(symbol, position, plan, quote, "CORE", summary)

    def protection_poll(self, interval: float) -> float:
        """Keep the event wakeup and ordinary risk polling independent of write cooldowns."""
        if not self.protection_urgent:
            return interval
        remaining = (self._account_retry_at or self._placement.retry_at) - self._now().timestamp()
        return min(interval, 2.5, remaining if remaining > 0 else 2.5)

    def _placement_throttled(self, symbol: str, error: Exception, summary: LoopSummary, *, batch=False) -> None:
        delay = self._placement.pause(error, self._now(), save=not batch)
        self._deadline_warning(delay, summary)
        summary.events.append(LoopEvent(
            "rate_limit_backoff", symbol,
            f"order placement throttled for {delay:g}s, monitoring fills and prices, no new exposure"))

    def _protection_gap(self, symbol: str, shares: int, summary: LoopSummary, reason: str, *, urgent=False) -> None:
        now = self._now().timestamp()
        since, next_alert, prior = self._protection_gaps.get(symbol, (now, 0, 0))
        if urgent or prior != shares or now >= next_alert:
            summary.events.append(LoopEvent(
                "protection_gap", symbol,
                f"{shares} shares without confirmed broker protection for {max(0, now - since):.1f}s, "
                f"additional exposure blocked, {reason}"))
            next_alert = now + 10
        self._protection_gaps[symbol] = since, next_alert, shares

    def _clear_protection_gap(self, symbol: str, summary: LoopSummary, reason: str) -> None:
        self._awaiting_confirmation.pop(symbol, None)
        self._unguarded_levels.pop(symbol, None)
        gap = self._protection_gaps.pop(symbol, None)
        if gap:
            summary.events.append(LoopEvent(
                "protection_restored", symbol, f"{reason} after {max(0, self._now().timestamp() - gap[0]):.1f}s"))

    def _recover_submission(self, summary):
        from .execution_guard import reconcile
        now = self._now().timestamp()
        reason = "exact order, fills and holdings not yet confirmed"
        if isinstance(self.broker, WebullSandboxBroker) and now >= self._resolve_after:
            self._resolve_after = now + 5
            try:
                recovered = self._account_read(lambda: reconcile(self))
            except Exception as exc:
                if isinstance(exc, _AccountReadUnavailable) or is_rate_limit_error(exc):
                    raise
                reason = f"identity or account read unavailable ({type(exc).__name__})"
            else:
                if recovered:
                    self._resolve_after = 0
                    summary.events.append(LoopEvent("submission_reconciled", "account",
                                                    "exact order identity, working set and holdings verified"))
                    return True
        summary.events.append(LoopEvent("order_submission_uncertain", "account",
                                        f"{reason}, orders blocked, reconcile directly if persistent"))
        self._deadline_warning(max(5, self._resolve_after - now), summary)
        return False

    def _verify_active_orders(self, summary):
        """Audit only after risk management. Conflicting remote orders need positive reconciliation."""
        from .execution_guard import matches_remote
        if not isinstance(self.broker, WebullSandboxBroker) or not getattr(self.broker, "session", None):
            return True
        now = self._now().timestamp()
        if now < self._next_active_audit:
            return not self._account_disputed
        self._next_active_audit = now + (5 if self._account_disputed else 120)
        working = {order.client_order_id: order for order in self.broker.open_orders()}
        try:
            remote = self.broker.remote_open_orders()
            if matches_remote(working, remote):
                if self._account_disputed:
                    summary.events.append(LoopEvent("broker_reconciled", "account", "working set now agrees"))
                self._account_disputed = False
                return True
            # Known orders can vanish temporarily while fills/cancels settle.
            # Missing rows alone cannot disprove direct order detail.
            if remote.keys() <= working.keys() and matches_remote({k: working[k] for k in remote}, remote):
                summary.events.append(LoopEvent("broker_inventory_lag", "account",
                                                "working list incomplete, retaining direct detail checks"))
                self._next_active_audit = now + 15
                return not self._account_disputed
            self._account_disputed = True
            self._next_active_audit = now + 5
            summary.events.append(LoopEvent("broker_discrepancy", "account",
                                            "unknown or conflicting broker orders, no blind cancellations"))
        except Exception as exc:
            summary.events.append(LoopEvent("broker_inventory_gap", "account",
                                            f"working list unavailable ({type(exc).__name__})"))
            self._next_active_audit = now + max(15, retry_delay(exc, 1, self._now()))
        return not self._account_disputed

    def _run_cycle(self, summary: LoopSummary) -> None:
        from .schedule import execution_priority
        if not self.protection_urgent and not (self.config.timed_trailing_mode and (
                execution_priority(self._now()) or self._near_close(180))):
            self._maybe_refresh_exchange_calendar(summary)
        if self.performance_store is not None and self.performance_store.data.get("submission_uncertain"):
            if not self._recover_submission(summary):
                return
        else:
            self._account_read(self._sync_orders)
        if not self.config.daily_peak_mode:
            self._reconcile_pending_entry(summary)
        self._log_fills(summary)
        positions = self._account_read(self.broker.get_positions)
        if self.config.timed_trailing_mode and self.performance_store is not None:
            # A single transiently empty position page must not strip a
            # recorded holding of all its working protection or exit orders.
            if any(trade["entry_quantity"] > trade["exit_quantity"]
                   and not (positions.get(symbol) and positions[symbol].quantity)
                   and (symbol in self._pending_exits or self._protection_orders(symbol))
                   for symbol, trade in self.performance_store.data["active"].items()):
                positions = self._account_read(self.broker.get_positions)
                summary.events.append(LoopEvent("position_rechecked", "account",
                                                "first positions read disagreed with outstanding exit coverage"))
                for symbol, trade in self.performance_store.data["active"].items():
                    shares = trade["entry_quantity"] - trade["exit_quantity"]
                    if shares > 0 and not (positions.get(symbol) and positions[symbol].quantity):
                        self._protection_gap(symbol, shares, summary, "holdings disagree with priced fills")
                        summary.events.append(LoopEvent("position_disputed", symbol,
                                                       "two empty reads without matching exit fills, retaining protection"))
                        return
        if getattr(self, "_maintenance_enabled", False):
            try:
                from .paper_health import capture_account
                capture_account(self, positions)
            except Exception:
                self._observed_account = (None, {})  # observations never gate exits
        if self._account_disputed and not self._verify_active_orders(summary):
            return
        if self._placement.blocked:
            try:
                verified = self._placement.reconcile(self.broker, self._now())
            except Exception as error:
                delay = self._placement.pause(error, self._now())
                self._deadline_warning(delay, summary)
                summary.events.append(LoopEvent(
                    "placement_unverified", "account",
                    f"cannot verify open orders ({type(error).__name__}), writes blocked, recheck in {delay:g}s"))
            else:
                if verified:
                    summary.events.append(LoopEvent(
                        "placement_reconciled", "account", "tracked orders, fills and holdings checked before retry"))
        for symbol in self._protection_gaps.keys() | self._awaiting_confirmation.keys():
            if not (positions.get(symbol) and positions[symbol].quantity):
                self._clear_protection_gap(symbol, summary, "position flat")
        if self.config.native_stop_orders or self._protection_order_ids:
            for order in self._protection_orders():
                position = positions.get(order.symbol)
                if position is None or not position.quantity:
                    self._cancel_protection(order.symbol, summary)
        if self.performance_store is not None:
            completed, reviews = self.performance_store.finalize(positions, self._now(), self._base_config, self._base_confirmation_score)
            for trade in completed:
                if "allocation_budget_usd" in trade:
                    # A fill may arrive while cancellation or liquidation is in flight.
                    # Only the reconciled ledger has the final campaign totals.
                    reason = trade.get("allocation_stop_reason", "trade settled")
                    totals = self._allocation_totals(Decimal(trade["allocation_budget_usd"]), trade)
                    summary.events.append(LoopEvent("allocation_summary", trade["symbol"], f"{reason}; {totals}"))
                if self.campaign_paths is not None:
                    try:
                        data = (getattr(self.recorder, "data_dir", None)
                                if isinstance(self.broker, WebullSandboxBroker) else None)
                        self.campaign_paths.finish(trade, data)
                    except Exception as error:
                        logging.getLogger("god_help_tradebot").warning("[recording_gap] path: %s", type(error).__name__)
                detail = f"P&L ${trade['realized_pnl_usd']} [{trade['outcome']}]"
                if trade.get("diagnostic"):
                    detail += f" diagnostic={trade['diagnostic']}"
                summary.events.append(LoopEvent("trade_completed", trade["symbol"], detail))
                refinement = trade.get("loss_refinement")
                if refinement is not None:
                    evidence = (f"{refinement['wins']}/5 main net wins through main trade "
                                f"{refinement['through_main_trade']}; " if "through_main_trade" in refinement else "")
                    summary.events.append(LoopEvent("loss_refinement", trade["symbol"],
                                                    evidence + f"tightened={refinement['changes']}; paused={refinement['paused']}"
                                                    + ("; main gates already at their tightening limits" if refinement.get("at_limits") else "")))
                if trade.get("fallback") is True:
                    summary.events.append(LoopEvent("fallback_trade_completed", trade["symbol"], detail))
            for review in reviews:
                if review.get("kind") == "fallback":
                    summary.events.append(LoopEvent(
                        "fallback_performance_review", "account",
                        f"{review['wins']}/5 net wins; target 4/5; batch P&L ${review['realized_pnl_usd']}; "
                        f"net ${review.get('net_pnl_usd')}; expectancy ${review.get('net_expectancy_usd')}; "
                        f"passed={review.get('passed')}; "
                        f"cumulative P&L ${review['cumulative_pnl_usd']}; "
                        f"through fallback trade {review['through_trade']}; tightening level {review['tightening_level']}/4",
                    ))
                else:
                    tiers = ""
                    if "main_trades" in review:
                        tiers = (f"; main {review['main_wins']}/{review['main_trades']}, fallback {review['fallback_wins']}/{review['fallback_trades']}"
                                 f"; fallback level {review['fallback_level']}/4 (persistent)"
                                 + ("; main gates already at their tightening limits" if review.get("at_limits") else ""))
                    summary.events.append(LoopEvent("trade_performance_review", "account",
                                                    f"{review['wins']}/5 winners; target 4/5; tightened={review['changes']}; paused={review['paused']}{tiers}; "
                                                    f"batch P&L={review.get('realized_pnl_usd', 'n/a')}; cumulative P&L={review.get('cumulative_pnl_usd', 'n/a')}"))
            self.config = self.performance_store.effective_config(self._base_config)
            self.min_confirmation_score = max(
                self._base_confirmation_score,
                self.performance_store.data["adaptive"].get("min_confirmation_score", 0),
                self.performance_store.data.get("loss_adaptive", {}).get("min_confirmation_score", 0),
            )
        for symbol in self._filled_exits_pending_reconcile:
            position = positions.get(symbol)
            if (position is None or position.quantity == 0) and not (
                self._pending_limit and self._pending_limit["symbol"] == symbol
            ):
                self.exit_plans.pop(symbol, None)
                self._entry_fills.pop(symbol, None)
                self._exit_retry.pop(symbol, None)
                self._exit_alert_at.pop(symbol, None)
                self._exit_blocked.pop(symbol, None)
                self._exit_blocked_at.pop(symbol, None)
            else:
                self._flattened.discard(symbol)
        self._filled_exits_pending_reconcile.clear()
        for symbol in list(self._entry_fills):
            position = positions.get(symbol)
            if position is None or position.quantity == 0:
                self._entry_fills.pop(symbol, None)
        for cache in (self._peak_trackers, self._peak_books, self._peak_bars, self._peak_bar_backoff,
                      self._peak_log_at):
            for symbol in list(cache):
                position = positions.get(symbol)
                if position is None or position.quantity == 0:
                    cache.pop(symbol, None)
        if self._pending_entry is not None:
            pending = positions.get(self._pending_entry)
            if pending is not None and pending.quantity != 0:
                self._pending_entry = None  # fill is now visible; managed normally
        self._watchdog_pending_exits(summary, positions)
        self._protected_symbols.clear()
        self._target_symbols.clear()
        self._held_quotes.clear()
        for symbol, position in positions.items():
            if position.quantity != 0:
                summary.positions_seen[symbol] = position
                quote = None
                if self.config.timed_trailing_mode and self.flatten_before_close:
                    now = self._now().astimezone(EASTERN)
                    session = get_trading_session(now.date())
                    if session and session.market_open <= now < session.market_close and (
                            now >= session.exit_time or symbol in self._overdue_symbols(now.date())):
                        # Do not spend the closing minute getting depth or placing a new pair
                        # just to cancel it. The flatten pass below reconciles any existing legs.
                        continue
                if self.config.native_stop_orders and self._ensure_protection(symbol, position, summary):
                    self._protected_symbols.add(symbol)
                    self._clear_protection_gap(symbol, summary, "broker stop coverage confirmed")
                if self.config.timed_trailing_mode:
                    plan = self.exit_plans.get(symbol)
                    if plan and not plan.liquidation_requested and symbol not in self._pending_exits:
                        try:
                            quote = self._held_quotes.get(symbol) or self.broker.get_latest_quote(symbol)
                        except Exception as error:
                            summary.events.append(LoopEvent("held_quote_gap", symbol, _error_summary(error)))
                        if quote is not None and symbol not in self._held_quotes:
                            self._held_quotes[symbol] = quote
                            self._record_quotes([quote])
                self._maybe_exit(symbol, position, summary, quote)

        if self.config.daily_peak_mode:
            # Manage priced partial fills before chasing any unfilled entry
            # remainder. A protective exit cancels that remainder itself.
            self._reconcile_pending_entry(summary)
        if self.flatten_before_close:
            self._maybe_flatten(positions, summary)
            if self.config.timed_trailing_mode and self.recorder is not None:
                # Capture exit books only after the broker has received the request.
                for symbol in self._pending_exits:
                    if symbol in positions and symbol not in self._held_quotes:
                        try:
                            book = self.broker.get_latest_quote(symbol)
                        except Exception as error:
                            summary.events.append(LoopEvent("held_quote_gap", symbol, _error_summary(error)))
                        else:
                            if book is not None:
                                self._record_quotes([book])
        if self.config.full_account_allocation and self.performance_store.data.get("allocation"):
            with self._record_selection(allocation=True):
                self._maybe_allocate(positions, summary)

        if not self._startup_positions_checked:
            self._startup_positions_checked = True
            for symbol, position in positions.items():
                # No exit plan = orphaned (e.g. a flatten that never filled
                # popped the plan). Managed restarts restore plans and stay quiet.
                if position.quantity != 0 and symbol not in self.exit_plans:
                    summary.events.append(
                        LoopEvent(
                            "startup_position",
                            symbol,
                            f"WARNING: {position.quantity} shares open at startup with NO exit plan; "
                            "the day-trade rule may have been broken — managing it now",
                        )
                    )

        if (self.allow_entries and not self.protection_urgent and not self._has_open_position(positions)
                and self._pending_entry is None and self._pending_limit is None):
            self._maybe_enter(summary)

        self._persist_plans()
        if self.config.timed_trailing_mode and self.performance_store and self.performance_store.data["active"]:
            if not self.protection_urgent and not execution_priority(self._now()) and not self._near_close(180):
                self._verify_active_orders(summary)
        if self.config.daily_peak_mode and self.performance_store is not None:
            if not self.config.timed_trailing_mode:
                self._review_peaks(summary)
            if not self._near_close(180):
                self._review_top_movers(summary)
        if self.performance_store is not None and not self.config.daily_peak_mode:
            for day, hit, hits, count in self.performance_store.review_take_profit(
                self._now(), observe=self.allow_entries and not self.performance_store.data["paused"],
            ):
                summary.events.append(LoopEvent(
                    "take_profit_session", "account",
                    f"{day} realized +30% (long or short): {'hit' if hit else 'miss'}; {hits}/{count} sessions; target 4/5",
                ))
                if count == 5:
                    summary.events.append(LoopEvent(
                        "take_profit_review", "account",
                        f"{hits}/5 sessions hit +30%; target 4/5; prepop_priority={self.performance_store.prioritize_prepop}",
                    ))

    def run(self, summary: LoopSummary | None = None) -> LoopSummary:
        """Poll until max_polls is reached; sleeps poll_seconds between cycles."""
        summary = summary or LoopSummary()
        if self.use_events:
            self.start_event_stream()
        try:
            while self.max_polls is None or summary.polls < self.max_polls:
                self.run_once(summary)
                if self._consecutive_errors >= self.max_consecutive_errors:
                    summary.events.append(
                        LoopEvent("halt", "loop", f"stopped after {self._consecutive_errors} consecutive errors")
                    )
                    break
                if self.max_polls is not None and summary.polls >= self.max_polls:
                    break
                if self._consecutive_errors or (not self._account_retry_at and (
                        self._rate_limit_backoff_active or self._service_unavailable_backoff_active)):
                    time.sleep(self.error_backoff_seconds)
                else:
                    self.wait_for_poll(self.protection_poll(self.poll_seconds))
        finally:
            self.stop_event_stream()
        return summary

    def _sync_orders(self) -> None:
        """Refresh real broker order status when the adapter supports it."""
        sync = getattr(self.broker, "sync_orders", None)
        if callable(sync):
            sync()

    def start_event_stream(self) -> None:
        """Only wake the polling owner; never reconcile orders concurrently."""
        if not self.use_events or self._events_process is not None:
            return
        if not isinstance(self.broker, WebullSandboxBroker) or self.broker.session is None:
            return
        account_id = self.broker._resolve_account_id()
        config = self.broker.config
        # The SDK blocks in do_subscribe and exposes no unsubscribe method.
        ctx = multiprocessing.get_context("spawn")
        wake = ctx.Event()
        process = ctx.Process(target=_subscribe_sandbox_events, args=(config.api_key, config.api_secret, account_id, wake), daemon=True)
        process.start()
        self._order_wake, self._events_process = wake, process

    def wait_for_poll(self, seconds: float) -> None:
        if self._order_wake is None:
            time.sleep(seconds)
        else:
            self._order_wake.wait(seconds)
            self._order_wake.clear()

    def stop_event_stream(self) -> None:
        process = self._events_process
        if process is not None:
            if process.is_alive():
                process.terminate()
            process.join()
            process.close()
            self._events_process = self._order_wake = None

    def _has_open_position(self, positions: dict[str, Position]) -> bool:
        return any(position.quantity != 0 for position in positions.values())

    def _maybe_exit(self, symbol: str, position: Position, summary: LoopSummary, quote: Quote | None = None) -> None:
        plan = self.exit_plans.get(symbol)
        if plan is None:
            return
        if plan.liquidation_requested:
            if self.config.daily_peak_mode:
                self._maybe_flatten({symbol: position}, summary)
            return
        if symbol in self._pending_exits:
            return  # an exit order is already working; the watchdog chases it
        if not self.config.timed_trailing_mode:
            quote = self.broker.get_latest_quote(symbol)
        if quote is None:
            return
        if not self.config.daily_peak_mode:
            self._record_quotes([quote])
        if not self._can_trade_now():
            return
        session = self._exit_trading_session(symbol)
        if session == "CLOSED":
            return  # no supported session right now; resumes when one opens
        if self._exit_is_blocked(symbol, session):
            return  # already rejected this session; retry when the session changes

        try:
            if self.config.daily_peak_mode:
                self._maybe_stop_exit(symbol, position, plan, quote, session, summary)
                plan = self.exit_plans.get(symbol)
                if not self.config.timed_trailing_mode and plan is not None and not plan.liquidation_requested:
                    self._maybe_peak_exit(symbol, position, plan, quote, session, summary)
                return
            if plan.direction == "short":
                self._maybe_exit_short(symbol, position, plan, quote, session, summary)
                return
            if quote.bid >= plan.target_price:
                order, quantity = self._submit_exit_order(
                    symbol, OrderSide.SELL, abs(position.quantity), OrderType.MARKET,
                    summary, trading_session=session,
                )
                summary.exits.append(order)
                summary.events.append(
                    LoopEvent("take_profit_order", symbol, f"submitted {quantity} at {quote.bid}")
                )
                self._track_exit(symbol, order, OrderSide.SELL, quantity, summary)
                self._exit_blocked.pop(symbol, None)
            elif quote.bid <= plan.stop_price:
                order, quantity = self._submit_exit_order(
                    symbol, OrderSide.SELL, abs(position.quantity), OrderType.MARKET,
                    summary, trading_session="CORE",
                )
                summary.exits.append(order)
                summary.events.append(
                    LoopEvent("stop_loss_order", symbol, f"submitted {quantity} at {quote.bid}")
                )
                self._track_exit(symbol, order, OrderSide.SELL, quantity, summary)
                self._exit_blocked.pop(symbol, None)
        except _ExitReconciliationPending as exc:
            summary.events.append(LoopEvent("exit_reconciliation_wait", symbol, str(exc)))
        except Exception as exc:
            if self._is_deterministic_rejection(exc):
                self._block_exit(symbol, session)
                summary.events.append(
                    LoopEvent("exit_blocked", symbol, f"{session} rejected exit ({_error_summary(exc)}); {self._exit_retry_note(session)}")
                )
            else:
                raise
        finally:
            if self.config.daily_peak_mode and not self.config.timed_trailing_mode:
                self._record_quotes([quote])

    def _maybe_exit_short(
        self,
        symbol: str,
        position: Position,
        plan: ExitPlan,
        quote: Quote,
        session: str,
        summary: LoopSummary,
    ) -> None:
        """Short exit: buy to cover at the ask — target below entry, stop above."""
        if not self._core_session_open():
            return  # shorts can only be covered during regular hours
        quantity = abs(position.quantity)
        if quantity < 1:
            return
        if quote.ask <= plan.target_price:
            order, quantity = self._submit_exit_order(
                symbol, OrderSide.BUY, quantity, OrderType.MARKET, summary,
                trading_session=session,
            )
            summary.exits.append(order)
            summary.events.append(
                LoopEvent("take_profit_order", symbol, f"covered {quantity} at {quote.ask}")
            )
            self._track_exit(symbol, order, OrderSide.BUY, quantity, summary)
            self._exit_blocked.pop(symbol, None)
        elif quote.ask >= plan.stop_price:
            order, quantity = self._submit_exit_order(
                symbol, OrderSide.BUY, quantity, OrderType.MARKET, summary,
                trading_session="CORE",
            )
            summary.exits.append(order)
            summary.events.append(
                LoopEvent("stop_loss_order", symbol, f"covered {quantity} at {quote.ask}")
            )
            self._track_exit(symbol, order, OrderSide.BUY, quantity, summary)
            self._exit_blocked.pop(symbol, None)

    def _execution_terms(self, symbol: str, side: OrderSide, session: str,
                         *, force_limit: bool = False) -> tuple[OrderType, float | None]:
        limit_only = (symbol, session, self._now().astimezone(EASTERN).date()) in self._limit_only
        if not self.config.daily_peak_mode or (session == "CORE" and not force_limit and not limit_only):
            return OrderType.MARKET, None
        if session == "CLOSED":
            raise ValueError("no supported outside-hours session for this order")
        quote = self.broker.get_latest_quote(symbol)
        if quote is None or quote.symbol != symbol or any(not value.is_finite() or value <= 0 for value in (quote.bid, quote.ask, quote.last)) or quote.ask < quote.bid:
            raise _EntryPricingUnavailable("limit order requires a valid executable quote")
        return OrderType.LIMIT, float(self._buffered_limit(quote, side))

    def _buffered_limit(self, quote: Quote, side: OrderSide) -> Decimal:
        buy = side is OrderSide.BUY
        price = buffered_limit_price(quote.ask if buy else quote.bid, buy=buy,
                                     buffer_percent=self.config.max_limit_slippage_percent)
        if price <= 0:
            raise ValueError("invalid marketable limit price")
        return price

    def _entry_terms(self, symbol: str, side: OrderSide) -> tuple[OrderType, float | None]:
        if not self.config.daily_peak_mode or self.config.timed_trailing_mode:
            return OrderType.MARKET, None
        quote = self._entry_quote
        if quote is None or quote.symbol != symbol:
            raise _EntryPricingUnavailable("entry limit requires a current execution quote")
        return OrderType.LIMIT, float(self._buffered_limit(quote, side))

    def _exit_terms(self, symbol: str, side: OrderSide, session: str, *,
                    forced: bool = False, attempt: int = 0) -> tuple[OrderType, float | None]:
        """Use CORE MARKET for the opening strategy and a marketable limit for the legacy peak policy.

        A sell is placed below the lower of the bid and the last trade, a cover above the higher of the ask
        and the last trade, so it fills at once against the resting book; each unfilled re-price widens the
        collar (see risk.exit_limit_price).
        """
        if session == "CLOSED":
            raise ValueError("no supported outside-hours session for this order")
        if self.config.timed_trailing_mode:
            if session != "CORE":
                raise ValueError("market exits require CORE")
            return OrderType.MARKET, None
        quote = self.broker.get_latest_quote(symbol)
        if quote is None or quote.symbol != symbol:
            raise _ExitPricingUnavailable("exit limit requires a current quote")
        try:
            price = exit_limit_price(quote.bid, quote.ask, quote.last, sell=side is OrderSide.SELL,
                                     forced=forced, attempt=attempt)
        except ValueError as exc:
            raise _ExitPricingUnavailable(str(exc)) from exc
        return OrderType.LIMIT, float(price)

    def _exit_is_forced(self, symbol: str, plan: ExitPlan | None) -> bool:
        """Stops, failed protection and closing-minute or overdue liquidations start with the wider collar."""
        if plan is not None and plan.exit_trigger in FORCED_EXIT_TRIGGERS:
            return True
        now = self._now().astimezone(EASTERN)
        if symbol in self._overdue_symbols(now.date()):
            return True
        trading_day = get_trading_session(now.date())
        return trading_day is not None and now >= trading_day.exit_time

    @staticmethod
    def _market_unavailable(exc: Exception) -> bool:
        message = str(exc).upper().replace("_", " ")
        return MonitorLoop._is_deterministic_rejection(exc) and (
            (("MARKET" in message or "ORDER TYPE" in message) and any(text in message for text in (
                "NOT SUPPORT", "UNSUPPORTED", "NOT ALLOW", "NOT AVAILABLE",
            )))
            or "INSUFFICIENT BUYING POWER" in message
            or "INSUFFICIENT BUY POWER" in message
        )

    def _chunk_limit(self, symbol: str) -> int:
        if not self.config.timed_trailing_mode:
            return MAX_ORDER_QUANTITY
        day = self._now().astimezone(EASTERN).date()
        limit = self._chunk_limits.get((day, symbol), OPENING_CHUNK_LIMIT)
        if self.performance_store is not None:
            campaign = self.performance_store.data.get("allocation")
            if campaign and campaign["symbol"] == symbol and campaign.get("chunk_limit") and campaign.get("started_at"):
                if datetime.fromisoformat(campaign["started_at"]).astimezone(EASTERN).date() == day:
                    limit = min(limit, campaign["chunk_limit"])
        return limit

    def entry_reduced(self, symbol: str, side: OrderSide) -> bool:
        """An entry rejection, never the size of a remainder or protective stop, extends the deadline."""
        day = self._now().astimezone(EASTERN).date()
        if (day, symbol, side) in self._reduced_entries:
            return True
        campaign = self.performance_store.data.get("allocation") if self.performance_store else None
        return bool(campaign and campaign.get("entry_reduced") is True and campaign["symbol"] == symbol
                    and campaign["side"] == side.value and campaign.get("started_at")
                    and datetime.fromisoformat(campaign["started_at"]).astimezone(EASTERN).date() == day)

    def _entry_order_open(self, symbol: str, side: OrderSide, *, fallback: bool | None = None) -> bool:
        if self.config.timed_trailing_mode:
            if fallback is None:
                fallback = self._fallback_trade(symbol)
            reduced = self.entry_reduced(symbol, side)
            now = self._now()
            allowed = fallback_entry(now) if fallback else opening_entry(now, reduced=reduced)
            return allowed and self._market_open(reduced=reduced)
        return self._market_open() and (side is not OrderSide.SHORT or self._short_entry_open())

    def _scan_reserve(self) -> int:
        """While flat, release unused chunk capacity as the submission deadline approaches."""
        now = self._now().astimezone(EASTERN)
        session = get_trading_session(now.date())
        if phase(now) != "closed" and not opening_entry(now):
            return 8
        if session is None or not opening_entry(now):
            return 19
        seconds = int((session.market_open + OPENING_WINDOW - now).total_seconds())
        return min(12, max(3, (seconds + 4) // 5))

    def _reduce_chunk(self, symbol: str, requested: int, error: Exception, summary: LoopSummary,
                      role: str, *, entry_side: OrderSide | None = None) -> bool:
        if (not self.config.timed_trailing_mode or requested <= 1
                or not self._is_deterministic_rejection(error) or not self._is_quantity_rejection(error)):
            return False
        reduced = requested // 2
        day = self._now().astimezone(EASTERN).date()
        self._chunk_limits[day, symbol] = reduced
        if entry_side is not None:
            self._reduced_entries.add((day, symbol, entry_side))
        if self.performance_store is not None:
            campaign = self.performance_store.data.get("allocation")
            if campaign and campaign["symbol"] == symbol:
                campaign["chunk_limit"] = reduced
                if entry_side is not None and campaign["side"] == entry_side.value:
                    campaign["entry_reduced"] = True
                self.performance_store.save()
        summary.events.append(LoopEvent("share_limit_retry", symbol,
                                        f"{role}: broker rejected {requested} shares; reducing chunk to {reduced}"))
        return True

    def _submit_execution_order(self, symbol: str, side: OrderSide, quantity: int,
                                order_type: OrderType, summary: LoopSummary, *,
                                trading_session: str, limit_price: float | None = None,
                                entry: bool = False, fallback: bool = False,
                                main_pick: ProfiledCandidate | None = None,
                                entry_profile: str | None = None, campaign_value: float | None = None) -> PaperOrder:
        """Fall back only after a definite rejection, never an uncertain write."""
        if self._placement.blocked or (entry and self._protection_gaps):
            if entry:
                raise _EntryPricingUnavailable("order placement or protection reconciliation pending")
            raise _ExitReconciliationPending("awaiting order placement reconciliation")
        if self.performance_store is not None and self.performance_store.data.get("submission_uncertain"):
            raise ValueError("uncertain earlier submission requires broker reconciliation")
        if self.config.daily_peak_mode and trading_session == "CLOSED":
            raise ValueError("orders are disabled outside the trading window")
        if self.config.timed_trailing_mode:
            if order_type is not OrderType.MARKET or trading_session != "CORE" or limit_price is not None:
                raise ValueError("opening entries and discretionary exits must be CORE market orders")
        elif entry and self.config.daily_peak_mode and (order_type is not OrderType.LIMIT or trading_session != "CORE"):
            raise ValueError("regular-session entries must be CORE limit orders")
        reductions = 0
        while True:
            cap = self._chunk_limit(symbol) if entry and self.config.timed_trailing_mode else quantity
            requested = min(quantity, cap)
            sizing = None
            if entry and self.config.full_account_allocation:
                from .risk import allocation_quantity
                if self.config.timed_trailing_mode and not self._entry_order_open(symbol, side, fallback=fallback):
                    raise _EntryPricingUnavailable("entry window changed before submission; no order sent")
                buying_power = self._account_value()
                if buying_power is None or not Decimal(str(buying_power)).is_finite() or buying_power <= 0:
                    raise _EntryPricingUnavailable("positive current buying power required")
                if not self._spread_ok_at_entry(symbol, summary, max_spread=self._entry_spread_cap(fallback),
                                                stage="submit"):
                    raise _EntryPricingUnavailable("fresh executable quote within tier spread required at submission")
                quote = self._entry_quote
                if quote is None:
                    raise _EntryPricingUnavailable("current execution quote required")
                if fallback and not self._fallback_direction_valid(symbol, quote, summary):
                    raise _EntryPricingUnavailable("fallback setup reversed before submission")
                if main_pick is not None and not self._direction_still_valid(main_pick, summary):
                    raise _EntryPricingUnavailable("direction reversed before submission")
                price = quote.ask
                if order_type is OrderType.LIMIT:
                    price = self._buffered_limit(quote, side)
                    limit_price = float(price)
                power = Decimal(str(buying_power))
                remaining = power
                if side is OrderSide.SHORT or self.config.timed_trailing_mode:
                    # Neither delayed buying-power updates nor short proceeds can replenish the budget.
                    price = max(price, quote.ask)
                    campaign = self.performance_store.data.get("allocation")
                    active = self.performance_store.data["active"].get(symbol)
                    if campaign and campaign["symbol"] == symbol and active:
                        remaining = min(power, Decimal(campaign["budget"]) - Decimal(active["entry_notional"]))
                        if self.config.timed_trailing_mode and campaign.get("last_depth_at") and (
                                quote.asof is None or quote.asof <= datetime.fromisoformat(campaign["last_depth_at"])):
                            raise _EntryPricingUnavailable("waiting for new depth after the preceding entry chunk")
                    elif self.config.timed_trailing_mode and campaign_value is not None:
                        # A refreshed balance during the first attempt or a size retry
                        # cannot expand the budget frozen at the original decision.
                        remaining = min(power, Decimal(str(campaign_value)))
                affordable = allocation_quantity(power, price, remaining, order_type)
                requested = min(requested, affordable)
                if self.config.timed_trailing_mode:
                    # Displayed shares describe the book, not the broker's per-order
                    # limit. Only a definite size refusal halves the requested size.
                    depth = quote.bid_volume if side is OrderSide.SHORT else quote.ask_volume
                    funded = requested
                    # Leave room for a distinct protective stop for each successive full-sized fill.
                    working_sizes = {order.quantity for order in self._protection_orders(symbol)}
                    while requested > 0 and requested in working_sizes:
                        requested -= 1
                    if requested == 0 and 1 in working_sizes:
                        raise _EntryPricingUnavailable("no affordable distinct protective stop size")
                    if self._decision_books is not None:
                        # Diagnostic only. No cash balances or identifiers in the replay data.
                        sizing = dict(planned=quantity, cap=cap, affordable=affordable, depth_capped=False,
                                      sent=requested, distinct_adjustment=funded - requested,
                                      headroom_ok=(requested * price <= min(power * MARKET_ORDER_HEADROOM, remaining)),
                                      full_allocation=self.config.position_pct_of_account == 1)
                        if depth is not None and depth >= 1:
                            sizing["displayed"] = int(depth)
                if requested < 1 and order_type is OrderType.MARKET:
                    raise _EntryPricingUnavailable("buying power cannot fund a market order with required headroom")
                if requested < 1 and order_type is OrderType.LIMIT and side is OrderSide.BUY:
                    funded = affordable_buy_limit(quote.ask, buffer_percent=self.config.max_limit_slippage_percent,
                                                  buying_power=remaining)
                    if funded is not None:
                        requested = min(quantity, 1)
                        limit_price = float(funded)
                if requested < 1:
                    raise _EntryPricingUnavailable("available buying power cannot fund another whole share at the limit")
            if entry:
                self._decision_time = self._now()
            if entry and self.config.daily_peak_mode and (
                self._exit_trading_session(symbol) != trading_session or not self._entry_order_open(symbol, side, fallback=fallback)
            ):
                raise _EntryPricingUnavailable("entry window changed before submission; no order sent")
            journal = self._paper_journal()
            identity = {}
            if journal:
                identity = {"client_order_id": uuid.uuid4().hex}
                intent = PaperOrder(0, symbol, side, requested, order_type, trading_session=trading_session,
                                    limit_price=Decimal(str(limit_price)) if limit_price is not None else None,
                                    **identity)
                campaign = None
                if entry and self.config.full_account_allocation:
                    earlier = journal.data.get("allocation")
                    if earlier:
                        campaign = dict(earlier, key=intent.client_order_id, quantity=requested)
                        if self._entry_quote.asof:
                            campaign["last_depth_at"] = self._entry_quote.asof.isoformat()
                    elif campaign_value is not None:
                        campaign = self._campaign(intent, fallback, campaign_value)
                closing_reason = None
                if not entry:
                    day = self._now().astimezone(EASTERN).date()
                    if symbol in self._overdue_symbols(day):
                        closing_reason = "missed_prior_close"
                    elif self._near_close():
                        closing_reason = "closing_minute"
                journal.begin_submission([intent], "ENTRY" if entry else "EXIT", self._now(),
                                         fallback=fallback, entry_profile=entry_profile, campaign=campaign,
                                         closing_reason=closing_reason)
                if entry and (not self._entry_order_open(symbol, side, fallback=fallback)
                              or not self._entry_quote or not self._entry_quote.asof
                              or not 0 <= (self._now() - self._entry_quote.asof).total_seconds() <= 30):
                    journal.submission_result("expired", self._now())
                    raise _EntryPricingUnavailable("entry window or book expired during durable write, no submission")
            try:
                placed = self.broker.submit_order(
                    symbol, side, requested, order_type, trading_session=trading_session,
                    **identity,
                    **({"limit_price": limit_price} if limit_price is not None else {}),
                )
                if journal:
                    if placed.client_order_id != identity["client_order_id"]:
                        raise RuntimeError("Contradictory order receipt")
                    self._watch_order(placed, journal.data["orders"][placed.client_order_id])
                    journal.submission_result("accepted", self._now())
                if entry and self._decision_books is not None:
                    self._entry_choice = {"symbol": symbol, "side": side.value, "fallback": fallback,
                                          "quantity": placed.quantity}
                    self._entry_sizing = sizing
                    if isinstance(self.broker, WebullSandboxBroker):
                        self._decision_entry = placed
                self._placement.accepted()
                if entry and self.config.full_account_allocation and self.config.timed_trailing_mode:
                    summary.events.append(LoopEvent(
                        "entry_order_accepted", symbol,
                        f"{side.value} requested={placed.quantity} cap={cap} displayed={depth} "
                        f"distinct_adjustment={funded - requested} size_retries={reductions}; awaiting fills"))
                return placed
            except Exception as exc:
                if journal:
                    if not journal.data.get("submission_uncertain"):
                        raise
                    outcome = ("throttled" if is_placement_throttle(exc) else
                               "rejected" if self._is_deterministic_rejection(exc) else "uncertain")
                    if outcome == "throttled":
                        self._placement_throttled(symbol, exc, summary, batch=True)
                    elif outcome == "uncertain":
                        summary.events.append(LoopEvent("order_submission_uncertain", symbol,
                                                        "unanswered order, checking broker before further writes"))
                    journal.submission_result(outcome, self._now(), exc)
                if self.config.timed_trailing_mode and is_placement_throttle(exc):
                    if not journal:
                        self._placement_throttled(symbol, exc, summary)
                    if entry:
                        raise _EntryPricingUnavailable("entry throttled, waiting for reconciliation") from exc
                    self._protection_gap(symbol, requested, summary, "exit placement throttled", urgent=True)
                    raise _ExitReconciliationPending("exit throttled, waiting for reconciliation") from exc
                if (entry and side is OrderSide.SHORT and self._decision_books is not None
                        and isinstance(self.broker, WebullSandboxBroker) and self._is_deterministic_rejection(exc)
                        and any(marker in str(exc).lower() for marker in (
                            "openapi_no_borrow", "not easy to borrow", "no longer easy to borrow", "not shortable"))):
                    self._borrow_denied.add(symbol)
                if (entry and self._decision_books is not None and self._is_deterministic_rejection(exc)
                        and self._is_quantity_rejection(exc)):
                    self._rejected_sizes[f"{symbol}:{side.value}"] = requested
                    self._decision_time = None
                if (entry and reductions < MAX_SHARE_REDUCTIONS
                        and self._reduce_chunk(symbol, requested, exc, summary, "entry", entry_side=side)):
                    reductions += 1
                    continue  # refresh buying power, depth and session before every smaller attempt
                if not (self.config.daily_peak_mode and not self.config.timed_trailing_mode and order_type is OrderType.MARKET
                        and self._market_unavailable(exc)):
                    if (self.performance_store is not None and not journal and not self._is_deterministic_rejection(exc)
                            and not is_placement_throttle(exc)):
                        # A throttled request was never processed; only an unanswered one is uncertain.
                        self.performance_store.data["submission_uncertain"] = {
                            "symbol": symbol, "side": side.value, "quantity": requested,
                            "at": self._now().isoformat(), "error_type": type(exc).__name__,
                        }
                        self.performance_store.save()
                        summary.events.append(LoopEvent(
                            "order_submission_uncertain", symbol,
                            "submission failed without a definite rejection; automatic resubmission blocked",
                        ))
                    raise
                self._limit_only.add((symbol, trading_session, self._now().astimezone(EASTERN).date()))
                order_type, limit_price = self._execution_terms(symbol, side, trading_session, force_limit=True)
                summary.events.append(LoopEvent(
                    "market_limit_fallback", symbol,
                    "market order explicitly rejected; retrying as a freshly priced limit",
                ))

    def _paper_journal(self):
        if self.config.timed_trailing_mode and isinstance(self.broker, WebullSandboxBroker):
            return self.performance_store
        return None

    def _maybe_stop_exit(self, symbol: str, position: Position, plan: ExitPlan,
                         quote: Quote, session: str, summary: LoopSummary) -> None:
        """Software guards behind the broker-held legs for both tiers."""
        short = position.quantity < 0
        price = quote.ask if short else quote.bid
        if not all(p.is_finite() and p > 0 for p in (quote.bid, quote.ask)) or quote.ask < quote.bid:
            return
        if self.config.timed_trailing_mode:
            from .execution_evidence import fresh, source_time
            if quote.symbol != symbol or not fresh(source_time(quote.asof), self._now(), MAX_QUOTE_AGE_SECONDS):
                return
            self._stop_at_protection(quote, summary)
        entry = self._entry_fills.get(symbol, position.average_price)
        if entry.is_finite() and entry > 0:
            stop_pct, target_pct = exit_fractions(self.config, self._fallback_trade(symbol))
            stop = entry * (1 + stop_pct if short else 1 - stop_pct)
            target = entry * (1 - target_pct if short else 1 + target_pct)
            if (stop, target) != (plan.stop_price, plan.target_price):
                plan = dataclasses.replace(plan, stop_price=stop, target_price=target)
                self.exit_plans[symbol] = plan
                self._persist_plans()
        unguarded = self._unguarded_levels.get(symbol)
        if self.config.timed_trailing_mode and session == "CORE" and symbol not in self._target_symbols:
            # Match the missing leg's own fill basis even when earlier chunks still have their targets.
            working = self._protection_orders(symbol)
            paired = {o.combo_id for o in working if o.leg == TAKE_PROFIT_LEG}
            thresholds = [unguarded[1]] if unguarded else []
            if self.performance_store is not None:
                for stop in working:
                    if stop.leg == TAKE_PROFIT_LEG or stop.combo_id in paired:
                        continue
                    record = self.performance_store.data["orders"].get(self.performance_store.key(stop), {})
                    if record.get("basis"):
                        pct = exit_fractions(self.config, self._fallback_trade(symbol))[1]
                        raw = Decimal(record["basis"]) * (1 - pct if short else 1 + pct)
                        thresholds.append(self._leg_price(raw, up=not short))
            threshold = (max if short else min)(thresholds, default=plan.target_price)
            if price <= threshold if short else price >= threshold:
                self._request_signal_exit(symbol, position, plan, "take_profit_order",
                                          f"touch={price}; take-profit={threshold}; no working broker target", summary)
                return
        software_stop = unguarded[0] if unguarded else plan.stop_price
        if (not self.config.native_stop_orders or session != "CORE" or symbol not in self._protected_symbols) and (
            (short and price >= software_stop) or (not short and price <= software_stop)
        ):
            self._request_signal_exit(symbol, position, plan, "stop_loss_order",
                                      f"touch={price}; protective stop={software_stop}", summary)

    def _fallback_trade(self, symbol: str) -> bool:
        if self.performance_store is None:
            return False
        trade = self.performance_store.data["active"].get(symbol)
        if trade is not None:
            return trade.get("fallback") is True
        allocation = self.performance_store.data.get("allocation")
        if allocation and allocation["symbol"] == symbol:
            return allocation["fallback"] is True
        return any(record["role"] == "ENTRY" and record["symbol"] == symbol and record.get("fallback") is True
                   for record in self.performance_store.data["orders"].values())

    def _maybe_peak_exit(self, symbol: str, position: Position, plan: ExitPlan,
                         quote: Quote, session: str, summary: LoopSummary) -> None:
        """Exit into a confirmed peak read from price, volume, momentum, order book and news together.

        The closing-minute exit and the broker-held 10% stop stay the backstops, so a missing or failing data
        feed only ever means "no peak call", never a skipped exit.
        """
        if session != "CORE" or symbol in self._pending_exits:
            return
        now = self._now()
        eastern = now.astimezone(EASTERN)
        market = get_trading_session(eastern.date())
        if market is None or eastern >= market.exit_time:
            return
        if not all(value.is_finite() and value > 0 for value in (quote.bid, quote.ask)) or quote.ask < quote.bid:
            return
        entry = self._entry_fills.get(symbol, position.average_price)
        if not entry.is_finite() or entry <= 0:
            return
        store = self.performance_store
        trade = store.data["active"].get(symbol) if store is not None else None
        direction = "short" if position.quantity < 0 else "long"
        tracker = self._peak_trackers.get(symbol)
        if tracker is None or tracker.direction != direction:
            # The bar that contains the entry also holds pre-entry prices, so the study starts a minute later.
            opened = datetime.fromisoformat(trade["opened_at"]) if trade else now
            tracker = PeakTracker(direction, float(entry), int(opened.timestamp() // 60) + 1)
            self._peak_trackers[symbol] = tracker
        tracker.entry_price = float(entry)
        params = (store.peak_params(store.peak_tier(trade), self.config) if store is not None and trade
                  else self._default_peak_params())
        samples = self._peak_books.setdefault(symbol, deque(maxlen=8))
        if all(size is not None and size.is_finite() and size > 0 for size in (quote.bid_volume, quote.ask_volume)):
            samples.append(BookSample(float(quote.bid), float(quote.ask), float(quote.bid_volume), float(quote.ask_volume)))
        bars = self._peak_minute_bars(symbol, now) or []
        session_start = int(market.market_open.timestamp() // 60)
        price = float((quote.bid + quote.ask) / 2)
        from .peakstudies import STUDY_RULES, clean_context

        replay = getattr(self.broker, "peak_inputs", {}).get(symbol)
        context = (replay.get("context", {}) if replay is not None else
                   self.peak_context.snapshot(symbol, now, price, bars=bars, quote=quote)
                   if self.peak_context is not None else {})
        context = clean_context(context, now.timestamp())
        news = self._peak_news_signal(symbol, direction)
        if replay is not None:
            recorded_news = replay.get("news", {})
            news = (NewsSignal(recorded_news["pressure"], recorded_news["freshness"])
                    if recorded_news.get("direction") == direction and
                    0 <= now.timestamp() - replay["asof"] <= 90 else NewsSignal())
        self._peak_inputs[symbol] = {
            "rules": STUDY_RULES, "asof": now.timestamp(), "context": context,
            "bars": [[b.minute, b.open, b.high, b.low, b.close, b.volume] for b in bars],
            "news": {"direction": direction, "pressure": news.pressure, "freshness": news.freshness},
        }
        reading = tracker.update(
            price=price, bars=bars, book=list(samples), news=news,
            params=params, minutes_to_close=(market.exit_time - eastern).total_seconds() / 60.0,
            session_start_minute=session_start, tape_buy_share=None,
            vwap=vwap_since(bars, session_start), minute=int(now.timestamp() // 60),
            context=context, now=now.timestamp(),
        )
        clock = now.timestamp()
        if clock - self._peak_log_at.get(symbol, 0.0) >= PEAK_WATCH_LOG_SECONDS:
            self._peak_log_at[symbol] = clock
            summary.events.append(LoopEvent(
                "peak_watch", symbol,
                f"{direction} price={price:.4f} extreme={tracker.extreme:.4f} bars={len(bars)} book={len(samples)} "
                f"confirm={tracker.consecutive}/{params.confirm_polls}; {reading.summary()}"))
        if tracker.exit_ready(params):
            self._request_signal_exit(symbol, position, plan, "peak_exit_order", reading.summary(), summary)

    def _default_peak_params(self) -> PeakParams:
        config = self.config
        return PeakParams(exit_score=config.peak_exit_score, confirm_polls=config.peak_confirm_polls,
                          min_run_percent=config.peak_min_run_percent, reversal_percent=config.peak_reversal_percent,
                          news_weight=config.peak_news_weight)

    def _fetch_peak_bars(self, symbol: str, now: datetime) -> list[PeakBar] | None:
        fetch = getattr(self.broker, "recent_minute_bars", None)
        if callable(fetch):
            return fetch(symbol, now)
        if isinstance(self.broker, WebullSandboxBroker) and self.broker.session is not None:
            from .orderflow import recent_minute_bars
            return recent_minute_bars(self.broker, symbol, now)
        return None

    def _peak_minute_bars(self, symbol: str, now: datetime) -> list[PeakBar] | None:
        """Completed one-minute bars for the detector, cached for a few seconds.

        The peak signal is optional: a failed or rate-limited read waits a minute and falls back to the last
        good bars (or none, and the detector abstains) instead of feeding the loop's global error backoff.
        """
        clock = now.timestamp()
        cached = self._peak_bars.get(symbol)
        if cached is not None and clock - cached[0] < PEAK_BAR_REFRESH_SECONDS:
            return cached[1]
        stale = cached[1] if cached is not None else None
        if clock < self._peak_bar_backoff.get(symbol, 0.0):
            return stale
        try:
            bars = self._fetch_peak_bars(symbol, now)
        except Exception:
            bars = None
        if bars is None:
            self._peak_bar_backoff[symbol] = clock + PEAK_BAR_BACKOFF_SECONDS
            return stale
        self._peak_bars[symbol] = (clock, bars)
        return bars

    def _peak_news_signal(self, symbol: str, direction: str) -> NewsSignal:
        """Direction-aware news evidence; never blocks, and a failing feed means neutral news."""
        service = self.peak_news
        if service is None:
            return NewsSignal()
        try:
            signal = service.signal(symbol, direction)
        except Exception:
            return NewsSignal()
        return signal if isinstance(signal, NewsSignal) else NewsSignal()

    def _request_signal_exit(self, symbol: str, position: Position, plan: ExitPlan,
                             trigger: str, detail: str, summary: LoopSummary) -> None:
        self.exit_plans[symbol] = dataclasses.replace(plan, liquidation_requested=True, exit_trigger=trigger,
                                                     exit_requested_at=plan.exit_requested_at or self._now().isoformat())
        self._persist_plans()
        if self.performance_store is not None:
            self.performance_store.note_exit_trigger(symbol, trigger, detail)
        self._stop_allocation(summary, trigger)
        summary.events.append(LoopEvent("exit_triggered", symbol, f"{trigger}: {detail}"))
        if not self._account_retry_at:
            self._maybe_flatten({symbol: position}, summary)

    def _protection_orders(self, symbol: str | None = None) -> list[PaperOrder]:
        return [order for order in self._tracked_orders() if order.order_id in self._protection_order_ids
                and order.status is OrderStatus.OPEN and (symbol is None or order.symbol == symbol)]

    def _cancel_protection(self, symbol: str, summary: LoopSummary) -> bool:
        if self._account_disputed or self.performance_store and self.performance_store.data.get("submission_uncertain"):
            return False
        if self.config.timed_trailing_mode and isinstance(self.broker, WebullSandboxBroker):
            return self._request_leg_cancels(symbol, summary)
        reconciled = True
        for order in self._protection_orders(symbol):
            before = order.filled_quantity
            self._cancel_sent_at[order.order_id] = self._now().timestamp()
            canceled = self._cancel_confirmed(order.order_id, symbol, summary)
            self._log_fills(summary)
            if not canceled or order.filled_quantity != before:
                plan = self.exit_plans.get(symbol)
                if not self.config.timed_trailing_mode or not plan or not plan.liquidation_requested:
                    return False
                reconciled = False
        return reconciled

    def _request_leg_cancels(self, symbol: str, summary: LoopSummary) -> bool:
        """Ask Webull once to cancel every working leg and let the next order sync confirm it.

        Confirming each leg inline costs two order-detail reads per leg; with a bracket per opening chunk that
        alone can exhaust the per-minute detail quota just when an exit needs it. A leg still working
        CANCEL_RESEND_SECONDS after its request is asked again. True only once no leg is working.
        """
        orders = self._protection_orders(symbol)
        clock = self._now().timestamp()
        sent = 0
        for order in orders:
            last = self._cancel_sent_at.get(order.order_id)
            if last is not None and clock - last < CANCEL_RESEND_SECONDS:
                continue
            try:
                self.broker.cancel_order(order.order_id)
            except Exception as error:
                if "ongoing cancellation" not in str(error).lower() and not self._is_deterministic_rejection(error):
                    raise  # a throttled or unanswered request is retried from the next cycle
            finally:
                order.status = OrderStatus.OPEN  # only the broker's order status confirms the cancellation
            sent += 1
            self._cancel_requested.add(order.order_id)
            self._cancel_sent_at[order.order_id] = clock
            if self.performance_store is not None:
                tracked = self.performance_store.data["orders"].get(self.performance_store.key(order))
                if tracked is not None and tracked.get("cancel_requested") is not True:
                    tracked["cancel_requested"] = True
                    self.performance_store.save()
        if sent:
            summary.events.append(LoopEvent("protection_cancel_requested", symbol,
                                            f"{sent} broker leg(s); {len(orders)} awaiting confirmation; no competing exit until then"))
        return not orders

    def _ensure_protection(self, symbol: str, position: Position, summary: LoopSummary) -> bool:
        """A broker stop is not a discretionary exit and must never be chased at market."""
        if self.config.timed_trailing_mode:
            return self._ensure_bracket_protection(symbol, position, summary)
        plan = self.exit_plans.get(symbol)
        if plan is None or symbol in self._pending_exits:
            return False
        if plan.liquidation_requested and not self._exit_is_blocked(symbol, self._exit_trading_session(symbol)):
            return False  # a latched exit cancels the stop; only a definitely rejected one leaves the position bare
        if self.performance_store is None:
            raise RuntimeError("native stop protection requires the persistent ledger")
        trade = self.performance_store.data["active"].get(symbol)
        if trade is None:
            summary.events.append(LoopEvent("protection_wait", symbol, "priced entry not reconciled; no additional exposure"))
            return False
        if trade["exit_quantity"] and not plan.liquidation_requested:
            return False  # a latched plan only gets here after a definite rejection: the unsold shares need their stop
        rejected = [order for order in self._tracked_orders() if order.order_id in self._protection_order_ids
                    and order.symbol == symbol and order.broker_status in ("REJECTED", "FAILED")]
        if rejected:
            self._protection_order_ids.difference_update(order.order_id for order in rejected)
            self._request_signal_exit(symbol, position, plan, "protection_failure_exit",
                                      "broker rejected protective stop after submission", summary)
            return False
        remaining = trade["entry_quantity"] - trade["exit_quantity"]
        if remaining != abs(position.quantity) or (position.quantity < 0) != (trade["direction"] == "short"):
            summary.events.append(LoopEvent("protection_wait", symbol, "position and ledger disagree; no additional exposure"))
            return False
        short = position.quantity < 0
        raw_stop = Decimal(trade["entry_notional"]) * (Decimal("1.10") if short else Decimal("0.90")) / trade["entry_quantity"]
        tick = Decimal("0.01") if raw_stop >= 1 else Decimal("0.0001")
        stop = raw_stop.quantize(tick, rounding=ROUND_FLOOR if short else ROUND_CEILING)
        side = OrderSide.BUY if short else OrderSide.SELL
        orders = self._protection_orders(symbol)
        if any(order.stop_price != stop or order.side is not side for order in orders) or sum(
            order.quantity - order.filled_quantity for order in orders
        ) > remaining:
            if not self._cancel_protection(symbol, summary):
                return False
            current = self._account_read(lambda: self.broker.get_position(symbol))
            if current is None or current.quantity != position.quantity:
                return False
            orders = []
        if any(order.broker_status not in ("SUBMITTED", "PARTIAL_FILLED") for order in orders):
            summary.events.append(LoopEvent("protection_wait", symbol, "stop submitted; awaiting broker working status"))
            return False
        covered = sum(order.quantity - order.filled_quantity for order in orders)
        sent = {order.quantity for order in orders}
        reductions = 0
        while covered < remaining:
            quantity = min(self._chunk_limit(symbol), remaining - covered)
            while quantity > 1 and quantity in sent:
                quantity -= 1
            client_id = uuid.uuid4().hex
            intent = PaperOrder(0, symbol, side, quantity, OrderType.STOP, stop_price=stop,
                                client_order_id=client_id, trading_session="CORE", time_in_force="GTC")
            self.performance_store.track_order(intent, "PROTECTION")
            try:
                order = self.broker.submit_order(symbol, side, quantity, OrderType.STOP,
                                                 stop_price=float(stop), trading_session="CORE",
                                                 time_in_force="GTC", client_order_id=client_id)
            except Exception as error:
                if self._is_deterministic_rejection(error):
                    self.performance_store.data["orders"].pop(client_id)
                    self.performance_store.save()
                    summary.events.append(LoopEvent("protection_rejected", symbol, _error_summary(error)))
                    sent.add(quantity)
                    if (reductions < MAX_SHARE_REDUCTIONS
                            and self._reduce_chunk(symbol, quantity, error, summary, "protection")):
                        reductions += 1
                        continue
                    attempts = self._protection_duplicates.get(symbol, 0)
                    if "DUPLICATE" in str(error).upper() and attempts < PROTECTION_DUPLICATE_RETRIES:
                        # Nothing was placed; the software stop still guards this cycle, so
                        # retry at once with a quantity no working stop already uses.
                        self._protection_duplicates[symbol] = attempts + 1
                        summary.events.append(LoopEvent("protection_retry", symbol,
                                                        f"duplicate stop details; resubmitting with a distinct quantity "
                                                        f"(attempt {attempts + 1}/{PROTECTION_DUPLICATE_RETRIES})"))
                        continue
                    self._request_signal_exit(symbol, position, plan, "protection_failure_exit",
                                              "broker rejected protective stop; aborting allocation", summary)
                    return False
                self.performance_store.data["submission_uncertain"] = {
                    "symbol": symbol, "client_order_id": client_id, "role": "PROTECTION",
                    "at": self._now().isoformat(), "error_type": type(error).__name__,
                }
                self.performance_store.save()
                raise
            self._protection_order_ids.add(order.order_id)
            self._exit_order_ids.add(order.order_id)
            sent.add(quantity)
            summary.events.append(LoopEvent("protective_stop_submitted", symbol,
                                            f"{side.value} {quantity}; stop={stop}; CORE GTC; acceptance must reconcile"))
            if isinstance(self.broker, WebullSandboxBroker):
                broker = self.broker
                record = self._account_read(lambda: broker.get_order_status(client_id))
                if record:
                    broker.apply_order_status(order, record)
            self._log_fills(summary)
            if order.filled_quantity:
                return False
            if order.status is not OrderStatus.OPEN:
                if order.status is OrderStatus.CANCELED and not order.filled_quantity:
                    self._protection_order_ids.discard(order.order_id)
                    self._request_signal_exit(symbol, position, plan, "protection_failure_exit",
                                              f"stop terminated: {order.broker_status}", summary)
                return False
            if order.broker_status != "SUBMITTED":
                summary.events.append(LoopEvent("protection_wait", symbol, "stop submitted; awaiting broker working status"))
                return False
            covered += quantity
        now = self._now().astimezone(EASTERN)
        if not self._core_session_open() and self._protection_warning_day != now.date():
            self._protection_warning_day = now.date()
            summary.events.append(LoopEvent("protection_session_warning", symbol,
                                            "broker stops trigger only in CORE; extended-hours emergency monitoring still requires this bot"))
        if covered == remaining:
            self._protection_duplicates.pop(symbol, None)
        return covered == remaining

    @staticmethod
    def _leg_price(raw: Decimal, *, up: bool) -> Decimal:
        tick = Decimal("0.01") if raw >= 1 else Decimal("0.0001")
        return raw.quantize(tick, rounding=ROUND_CEILING if up else ROUND_FLOOR)

    def _uncovered_basis(self, trade: dict, stops: list[PaperOrder], uncovered: int) -> Decimal:
        """Average price of the shares no working stop holds yet: total cost minus each working leg's own basis."""
        average = Decimal(trade["entry_notional"]) / trade["entry_quantity"]
        notional = Decimal(trade["entry_notional"])
        for order in stops:
            record = self.performance_store.data["orders"].get(self.performance_store.key(order)) or {}
            try:
                basis = Decimal(str(record["basis"]))
            except (KeyError, ArithmeticError, ValueError):
                return average
            notional -= basis * (order.quantity - order.filled_quantity)
        basis = notional / uncovered
        # A residual far from the average means a leg basis no longer describes its shares.
        return basis if basis.is_finite() and average / 2 <= basis <= average * 2 else average

    def _ensure_bracket_protection(self, symbol: str, position: Position, summary: LoopSummary) -> bool:
        """Hold every main-tier share under a broker take-profit limit and stop-loss stop; never reprice a leg.

        Each newly priced fill gets one GTC pair priced from that fill's own basis, so a later chunk never moves
        a working leg (repricing every chunk's stop was what exhausted the order quota on 2026-12-16). The first
        leg to execute liquidates the rest. A definite refusal of the pair degrades the rest of the day to a
        plain GTC stop plus the software target for either tier. True when every share has a working broker stop-loss.
        """
        plan = self.exit_plans.get(symbol)
        if plan is None or symbol in self._pending_exits:
            return False
        if plan.liquidation_requested and not self._exit_is_blocked(symbol, self._exit_trading_session(symbol)):
            return False  # a latched exit cancels the legs; only a definitely rejected one leaves the position bare
        if self.performance_store is None:
            raise RuntimeError("broker-held exits require the persistent ledger")
        trade = self.performance_store.data["active"].get(symbol)
        if trade is None:
            summary.events.append(LoopEvent("protection_wait", symbol, "priced entry not reconciled; no additional exposure"))
            return False
        if trade["exit_quantity"] and not plan.liquidation_requested:
            return False
        legs = [order for order in self._tracked_orders()
                if order.order_id in self._protection_order_ids and order.symbol == symbol]
        executed = {order.combo_id for order in legs if order.combo_id and order.filled_quantity}
        failed = [order for order in legs if order.broker_status in ("REJECTED", "FAILED") or (
            order.status is OrderStatus.CANCELED and not order.filled_quantity
            and order.order_id not in self._cancel_sent_at and order.combo_id not in executed)]
        if failed:
            self._protection_order_ids.difference_update(order.order_id for order in failed)
            reasons = ", ".join(sorted({str(order.broker_status or order.status.value) for order in failed}))
            if any(order.leg != TAKE_PROFIT_LEG for order in failed):
                self._request_signal_exit(symbol, position, plan, "protection_failure_exit",
                                          f"broker-held stop-loss ended without a fill ({reasons})", summary)
                return False
            summary.events.append(LoopEvent("bracket_target_lost", symbol,
                                            f"broker take-profit ended without a fill ({reasons}); the software target guards those shares"))
        remaining = trade["entry_quantity"] - trade["exit_quantity"]
        if remaining != abs(position.quantity) or (position.quantity < 0) != (trade["direction"] == "short"):
            summary.events.append(LoopEvent("protection_wait", symbol, "position and ledger disagree; no additional exposure"))
            return False
        short = position.quantity < 0
        side = OrderSide.BUY if short else OrderSide.SELL
        working = self._protection_orders(symbol)

        def held(orders: list[PaperOrder]) -> int:
            return sum(order.quantity - order.filled_quantity for order in orders)

        stops = [order for order in working if order.leg != TAKE_PROFIT_LEG]
        targets = [order for order in working if order.leg == TAKE_PROFIT_LEG]
        if any(order.side is not side for order in working) or held(stops) > remaining or held(targets) > remaining:
            summary.events.append(LoopEvent("protection_mismatch", symbol,
                                            f"working legs disagree with {remaining} held shares; replacing them"))
            if not self._cancel_protection(symbol, summary):
                return False
            current = self._account_read(lambda: self.broker.get_position(symbol))
            if current is None or current.quantity != position.quantity:
                return False
            stops, targets, working = [], [], []
        uncovered = remaining - held(stops)
        targeted = held(targets)
        if uncovered > 0:
            basis = self._uncovered_basis(trade, stops, uncovered)
            stop_pct, target_pct = exit_fractions(self.config, self._fallback_trade(symbol))
            take_profit = self._leg_price(basis * (1 - target_pct if short else 1 + target_pct), up=not short)
            stop_loss = self._leg_price(basis * (1 + stop_pct if short else 1 - stop_pct), up=not short)
            if self._placement.blocked:
                self._unguarded_levels[symbol] = stop_loss, take_profit
                self._protection_gap(symbol, uncovered, summary, "waiting for placement reconciliation")
                return False
            if ((symbol in self._protection_gaps or self._placement.attempts)
                    and not plan.liquidation_requested and self._core_session_open()):
                # A touch on the first eligible retry still belongs to the unprotected interval.
                self._unguarded_levels[symbol] = stop_loss, take_profit
                try:
                    quote = self.broker.get_latest_quote(symbol)
                except Exception as error:
                    summary.events.append(LoopEvent("held_quote_gap", symbol, _error_summary(error)))
                else:
                    if quote is not None:
                        self._held_quotes[symbol] = quote
                        self._record_quotes([quote])
                        self._maybe_stop_exit(symbol, position, plan, quote, "CORE", summary)
                        if self.exit_plans[symbol].liquidation_requested:
                            return False
            day = self._now().astimezone(EASTERN).date()
            sizes = {order.quantity for order in working}
            refused: set[int] = set()
            reductions = 0
            while uncovered > 0:
                quantity = min(self._chunk_limit(symbol), uncovered)
                while quantity > 1 and (quantity in sizes or quantity in refused):
                    quantity -= 1
                bracket = (day, symbol) not in self._bracket_blocked
                stop_id, target_id, combo_id = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
                intents = [PaperOrder(0, symbol, side, quantity, OrderType.STOP, stop_price=stop_loss,
                                      client_order_id=stop_id, trading_session="CORE", time_in_force="GTC",
                                      **({"combo_id": combo_id, "leg": STOP_LOSS_LEG} if bracket else {}))]
                if bracket:
                    intents.append(PaperOrder(0, symbol, side, quantity, OrderType.LIMIT, limit_price=take_profit,
                                              client_order_id=target_id, trading_session="CORE", time_in_force="GTC",
                                              combo_id=combo_id, leg=TAKE_PROFIT_LEG))
                journal = self._paper_journal()
                if journal:
                    journal.begin_submission(intents, "PROTECTION", self._now(), basis=basis)
                else:
                    for intent in intents:
                        self.performance_store.track_order(intent, "PROTECTION", basis=basis)
                try:
                    if bracket:
                        placed = self.broker.submit_position_bracket(
                            symbol, side, quantity, take_profit=take_profit, stop_loss=stop_loss,
                            take_profit_id=target_id, stop_loss_id=stop_id, combo_id=combo_id)
                    else:
                        placed = (self.broker.submit_order(symbol, side, quantity, OrderType.STOP,
                                                           stop_price=float(stop_loss), trading_session="CORE",
                                                           time_in_force="GTC", client_order_id=stop_id),)
                except Exception as error:
                    throttled = is_placement_throttle(error)
                    if journal:
                        outcome = ("throttled" if throttled else "rejected"
                                   if isinstance(error, CoverCheckFailed) or self._is_deterministic_rejection(error)
                                   else "uncertain")
                        if throttled:
                            self._placement_throttled(symbol, error, summary, batch=True)
                        journal.submission_result(outcome, self._now(), error)
                    if isinstance(error, CoverCheckFailed) or throttled or self._is_deterministic_rejection(error):
                        if not journal:
                            for intent in intents:
                                self.performance_store.data["orders"].pop(intent.client_order_id, None)
                            if throttled:
                                self._placement_throttled(symbol, error, summary)
                            else:
                                self.performance_store.save()
                        self._unguarded_levels[symbol] = stop_loss, take_profit
                    if isinstance(error, CoverCheckFailed):
                        summary.events.append(LoopEvent("protection_wait", symbol, str(error)))
                        self._protection_gap(symbol, uncovered, summary, "cover check failed")
                        return False
                    if throttled:
                        self._protection_gap(symbol, uncovered, summary, "broker throttled protection", urgent=True)
                        return False  # same-cycle quote checks can latch a market exit
                    if not self._is_deterministic_rejection(error):
                        if journal:
                            self._protection_gap(symbol, uncovered, summary,
                                                 "unanswered protection, reconciling exact legs", urgent=True)
                            raise
                        self.performance_store.data["submission_uncertain"] = {
                            "symbol": symbol, "client_order_id": stop_id, "role": "PROTECTION",
                            **({"combo_id": combo_id} if bracket else {}),
                            "at": self._now().isoformat(), "error_type": type(error).__name__,
                        }
                        self.performance_store.save()
                        self._protection_gap(symbol, uncovered, summary, "unknown placement outcome, manual review required",
                                             urgent=True)
                        raise
                    summary.events.append(LoopEvent("protection_rejected", symbol, _error_summary(error)))
                    refused.add(quantity)
                    if (reductions < MAX_SHARE_REDUCTIONS
                            and self._reduce_chunk(symbol, quantity, error, summary, "protection")):
                        reductions += 1
                        continue
                    attempts = self._protection_duplicates.get(symbol, 0)
                    if "DUPLICATE" in str(error).upper() and attempts < PROTECTION_DUPLICATE_RETRIES:
                        self._protection_duplicates[symbol] = attempts + 1
                        summary.events.append(LoopEvent("protection_retry", symbol,
                                                        f"duplicate order details; resubmitting with a distinct quantity "
                                                        f"(attempt {attempts + 1}/{PROTECTION_DUPLICATE_RETRIES})"))
                        continue
                    if bracket:
                        self._bracket_blocked.add((day, symbol))
                        refused.clear()  # a plain stop is a different order; the refused pair's size is free
                        summary.events.append(LoopEvent("bracket_degraded", symbol,
                                                        f"take-profit/stop-loss pair refused ({_error_summary(error)}); "
                                                        "plain GTC stop-loss plus the software take-profit for today"))
                        continue
                    self._request_signal_exit(symbol, position, plan, "protection_failure_exit",
                                              "broker rejected protective stop; aborting allocation", summary)
                    return False
                for order in placed:
                    self._protection_order_ids.add(order.order_id)
                    self._exit_order_ids.add(order.order_id)
                if journal:
                    if {o.client_order_id for o in placed} != {o.client_order_id for o in intents}:
                        raise RuntimeError("Contradictory protection receipt")
                    journal.submission_result("accepted", self._now())
                if self._placement.attempts:
                    self._placement.accepted()
                    self.performance_store.save()
                sizes.add(quantity)
                uncovered -= quantity
                if bracket:
                    targeted += quantity
                    summary.events.append(LoopEvent(
                        "protective_bracket_submitted", symbol,
                        f"{side.value} {quantity}; basis={basis:.4f}; take-profit={take_profit} limit; "
                        f"stop-loss={stop_loss} stop-market; CORE GTC; first execution liquidates the rest"))
                else:
                    summary.events.append(LoopEvent("protective_stop_submitted", symbol,
                                                    f"{side.value} {quantity}; stop={stop_loss}; CORE GTC; software take-profit={take_profit}"))
        now = self._now().astimezone(EASTERN)
        if not self._core_session_open() and self._protection_warning_day != now.date():
            self._protection_warning_day = now.date()
            summary.events.append(LoopEvent("protection_session_warning", symbol,
                                            "broker take-profit and stop-loss legs work only in CORE; no outside-hours execution"))
        self._protection_duplicates.pop(symbol, None)
        if isinstance(self.broker, WebullSandboxBroker) and any(
            order.broker_status != "SUBMITTED" or order.order_id in self._cancel_requested
            for order in self._protection_orders(symbol)
        ):
            since = self._awaiting_confirmation.setdefault(symbol, now.timestamp())
            if now.timestamp() - since >= 5 or symbol in self._protection_gaps:
                missing = remaining - held([o for o in self._protection_orders(symbol) if o.leg != TAKE_PROFIT_LEG
                                            and o.broker_status == "SUBMITTED" and o.order_id not in self._cancel_requested])
                if missing:
                    self._protection_gap(symbol, missing, summary, "awaiting working stop confirmation")
            summary.events.append(LoopEvent("protection_wait", symbol,
                                            "awaiting broker confirmation of working legs before adding shares"))
            return False
        if targeted >= remaining:
            self._target_symbols.add(symbol)
        return True

    @staticmethod
    def _is_deterministic_rejection(exc: Exception) -> bool:
        """HTTP 417 rejections (session/eligibility/params) won't fix themselves this cycle."""
        if isinstance(exc, (TimeoutError, ConnectionError)):
            return False
        status = getattr(exc, "http_status", None)
        if status is None:
            status = getattr(exc, "status_code", None)
        if status is None:
            match = re.search(r"HTTP(?: STATUS)?:?\s*(\d{3})", str(exc).upper())
            if match is not None:
                return match.group(1) == "417"
            return "OPENAPI_SIM_REJECTION" in str(exc)
        return str(status) == "417"

    @staticmethod
    def _is_quantity_rejection(exc: Exception) -> bool:
        """Identify a per-order share ceiling, never a funding or borrow refusal."""
        code = webull_error_code(exc).upper().split(";")[0].strip()
        size_codes = {"ORDER_RISK_RULE_SHARES", "ORDER_QUANTITY_EXCEED_LIMIT"}
        if code.removeprefix("OPENAPI_") in size_codes:
            return True
        message = str(exc).upper().strip()
        if message.startswith("OPENAPI_SIM_REJECTION: "):
            return message.removeprefix("OPENAPI_SIM_REJECTION: ").removeprefix("OPENAPI_") in size_codes
        # An explicit code takes precedence over any incidental wording.
        if code not in {"", "HTTP_417", type(exc).__name__.upper()}:
            return False
        return bool(re.search(r"\b(?:MAXIMUM QUANTITY(?: VALUE)?(?: ALLOWED)? PER ORDER|"
                              r"MAX(?:IMUM)? (?:ALLOWED )?ORDER QUANTITY EXCEEDED)\b", message))

    def _submit_exit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: OrderType,
        summary: LoopSummary,
        *,
        trading_session: str,
        limit_price: float | None = None,
        forced: bool = False,
        attempt: int = 0,
    ) -> tuple[Any, int]:
        """Retry a quantity-risk rejection with a smaller, managed exit order."""
        if self._account_disputed or self.performance_store and self.performance_store.data.get("submission_uncertain"):
            raise _ExitReconciliationPending("unverified account, retaining protection")
        if self._paper_journal():
            trade = self.performance_store.data["active"].get(symbol)
            if (not trade or trade["entry_quantity"] <= trade["exit_quantity"]
                    or (trade["direction"] == "long") != (side is OrderSide.SELL)):
                raise _ExitReconciliationPending("holding lacks a matched paper entry, manual reconciliation required")
        automatic_terms = limit_price is None
        if not self.config.daily_peak_mode and (order_type is not OrderType.MARKET or trading_session != "CORE"):
            raise ValueError("monitor exits must be CORE market orders")
        if self.config.daily_peak_mode:
            trading_session = self._exit_trading_session(symbol)
            if trading_session == "CLOSED":
                raise ValueError(f"{symbol} cannot trade in the current session; exit waits for the next session")
            if self._pending_limit is not None and self._pending_limit["symbol"] == symbol:
                pending_id = self._pending_limit["order_id"]
                pending_order = self._local_order(pending_id)
                if (pending_order is None or pending_order.status is OrderStatus.OPEN) and not self._cancel_confirmed(pending_id, symbol, summary):
                    raise _ExitReconciliationPending("entry cancellation not confirmed; exit waits for reconciliation")
                self._log_fills(summary)
                self._pending_limit = None
                self._pending_entry = None
            if limit_price is None:
                order_type, limit_price = self._exit_terms(symbol, side, trading_session, forced=forced, attempt=attempt)
        protected = self.config.native_stop_orders or bool(self._protection_orders(symbol))
        if protected:
            if not self._cancel_protection(symbol, summary):
                raise _ExitReconciliationPending("protective stop cancellation/fills not reconciled; no competing exit")
        if protected or self.config.daily_peak_mode:
            current = self._account_read(lambda: self.broker.get_position(symbol))
            if current is None or not current.quantity or (current.quantity > 0) != (side is OrderSide.SELL):
                raise _ExitReconciliationPending("broker position flat or direction changed after stop reconciliation")
            quantity = min(quantity, abs(current.quantity))
        if self.performance_store is not None:
            data = self.performance_store.data
            if any(item["symbol"] == symbol and item["role"] == "EXIT" for item in data["orders"].values()):
                raise _ExitReconciliationPending("previous exit is not reconciled; no replacement submitted")
            trade = data["active"].get(symbol)
            if trade is not None:
                if (trade["direction"] == "long") != (side is OrderSide.SELL):
                    raise _ExitReconciliationPending("position direction disagrees with ledger")
                quantity = min(quantity, trade["entry_quantity"] - trade["exit_quantity"])
                if quantity <= 0:
                    raise _ExitReconciliationPending("all recorded shares already exited; waiting for broker flatness")
        if self.config.daily_peak_mode:
            current_session = self._exit_trading_session(symbol)
            if current_session == "CLOSED":
                raise ValueError(f"{symbol} cannot trade after reconciliation; exit remains pending")
            if automatic_terms or current_session != trading_session:
                try:
                    order_type, limit_price = self._exit_terms(symbol, side, current_session, forced=forced, attempt=attempt)
                except Exception as exc:
                    # The stop is already cancelled: the exit goes out at the price that was good a moment ago
                    # rather than leaving the position with neither a stop nor an exit.
                    summary.events.append(LoopEvent(
                        "exit_quote_reused", symbol,
                        f"re-quote failed after the stop was cancelled ({_error_summary(exc)}); using the earlier limit {limit_price}"))
            trading_session = current_session
        requested = min(quantity, self._chunk_limit(symbol)) if self.config.full_account_allocation else quantity
        while requested > 0:
            try:
                order = self._submit_execution_order(
                    symbol,
                    side,
                    requested,
                    order_type,
                    summary,
                    trading_session=trading_session,
                    limit_price=limit_price,
                )
                if requested < quantity:
                    summary.events.append(
                        LoopEvent(
                            "exit_quantity_reduced",
                            symbol,
                            f"exit split: submitted {requested} of {quantity}; remainder remains managed",
                        )
                    )
                return order, requested
            except Exception as exc:
                if not self._is_deterministic_rejection(exc):
                    raise
                smaller = self._is_quantity_rejection(exc) and requested > 1
                if self.config.timed_trailing_mode:
                    if smaller:
                        self._reduce_chunk(symbol, requested, exc, summary, "exit")
                    if self._exit_trading_session(symbol) == "CLOSED":
                        raise _ExitReconciliationPending("session closed during exit submission") from exc
                    if self._near_close(EXIT_BLOCK_RETRY_SECONDS) or getattr(exc, "retry_after", None) is not None:
                        # A normal 120s rejection cooldown could consume the
                        # entire closing minute. Recheck orders and positions
                        # after a durable backoff, even for a smaller retry.
                        delay = self._placement.pause(exc, self._now())
                        self._deadline_warning(delay, summary)
                        raise _ExitReconciliationPending(
                            f"market exit rejected ({_error_summary(exc)}); verify account after {delay:g}s") from exc
                if not smaller:
                    raise
                requested = max(1, requested // 2)
        raise RuntimeError(f"unable to submit exit for {symbol}")

    def _can_trade_now(self) -> bool:
        """Check whether the current strategy can manage an exit in this session."""
        if self.config.daily_peak_mode:
            return self._exit_trading_session() != "CLOSED"
        return self._core_session_open()

    def _exit_trading_session(self, symbol: str | None = None) -> str:
        """Order session: CORE, ALL (extended hours) or CLOSED. Nothing trades overnight."""
        if self.config.daily_peak_mode and not self.config.timed_trailing_mode:
            session = equity_order_session(self._now())
            return "CLOSED" if session == "NIGHT" else session
        if self._core_session_open():
            return "CORE"
        return "CLOSED"

    def _maybe_flatten(self, positions: dict[str, Position], summary: LoopSummary) -> None:
        """Complete a latched exit and start the closing-minute exit for anything still open."""
        now = self._now().astimezone(EASTERN)
        trading_day = get_trading_session(now.date())
        closing = trading_day is not None and now >= trading_day.exit_time
        overdue = self._overdue_symbols(now.date()) if self.config.daily_peak_mode else set()
        due = {symbol for symbol, position in positions.items() if position.quantity and (closing or symbol in overdue)}
        if due:
            allocation = self.performance_store.data.get("allocation") if self.performance_store else None
            if allocation is None or allocation["symbol"] in due:
                self._stop_allocation(summary, "daily liquidation deadline")
            for symbol in due:
                position = positions[symbol]
                plan = self.exit_plans.get(symbol)
                if plan is None:
                    self.exit_plans[symbol] = ExitPlan(
                        symbol, abs(position.quantity), position.average_price, position.average_price,
                        "short" if position.quantity < 0 else "long", True,
                    )
                elif not plan.liquidation_requested:
                    self.exit_plans[symbol] = dataclasses.replace(plan, liquidation_requested=True)
            self._persist_plans()
        if not due and not any(plan.liquidation_requested for plan in self.exit_plans.values()):
            return
        today = trading_period_day(self._now()) if self.config.daily_peak_mode else self._now().date()
        if self._flattened_date != today:
            self._flattened.clear()
            self._flattened_date = today
        for symbol, position in positions.items():
            plan = self.exit_plans.get(symbol)
            if symbol not in due and (plan is None or not plan.liquidation_requested):
                continue
            if not position.quantity:
                continue
            now = self._now()
            if plan is not None and plan.liquidation_requested:
                if plan.exit_requested_at is None:
                    plan = dataclasses.replace(plan, exit_requested_at=now.isoformat())
                    self.exit_plans[symbol] = plan
                    self._persist_plans()
                elapsed = int((now - datetime.fromisoformat(plan.exit_requested_at)).total_seconds())
                if elapsed >= 30 and now.timestamp() >= self._exit_alert_at.get(symbol, 0):
                    self._exit_alert_at[symbol] = now.timestamp() + 60
                    summary.events.append(LoopEvent("exit_delayed", symbol,
                                                    f"{plan.exit_trigger or 'closing exit'} pending {elapsed}s; "
                                                    f"broker position={position.quantity}; reconciling before another exit"))
            if symbol in self._flattened:
                continue
            if symbol in self._pending_exits:
                continue  # an exit order is already working; the watchdog chases it
            if self._placement.blocked:
                # Keep existing legs in force while a replacement cannot be placed.
                continue
            session = self._exit_trading_session(symbol)
            if session == "CLOSED":
                continue  # no supported session right now; flattens when one opens
            if self._exit_is_blocked(symbol, session):
                continue  # deterministic rejection: retry only when the session changes (or after the CORE cool-down)
            if now.timestamp() < self._exit_retry.get(symbol, (0, 0))[0]:
                continue
            # Longs sell to flatten; shorts buy to cover.
            side = OrderSide.SELL if position.quantity > 0 else OrderSide.BUY
            quantity = abs(position.quantity)
            try:
                order, submitted_quantity = self._submit_exit_order(
                    symbol, side, quantity,
                    OrderType.LIMIT if self.config.daily_peak_mode else OrderType.MARKET, summary,
                    trading_session=session, forced=self._exit_is_forced(symbol, plan),
                )
                detail = (f"submitted {submitted_quantity} at market; session={session}"
                          if self.config.timed_trailing_mode else
                          f"submitted {submitted_quantity}; session={session}; type={order.order_type.value}"
                          f"; limit={order.limit_price}"
                          if self.config.daily_peak_mode else f"market-exit {submitted_quantity} before close")
                if self.config.daily_peak_mode and plan and not plan.exit_trigger:
                    reason = ("missed_prior_close" if symbol in overdue else
                              "closing_minute" if closing else "latched_exit")
                    detail += "; reason=" + reason
                    if reason != "latched_exit" and self.performance_store is not None:
                        self.performance_store.note_exit_trigger(symbol, reason)
            except _ExitReconciliationPending as exc:
                self._defer_exit(symbol, str(exc), summary)
                continue
            except ValueError as exc:
                if not self.config.daily_peak_mode:
                    raise
                summary.events.append(LoopEvent("exit_quote_wait", symbol, str(exc)))
                continue
            except Exception as exc:
                if self._ongoing_cancel(exc):
                    self._defer_exit(symbol, "broker cancellation in progress", summary)
                    continue
                if self._is_deterministic_rejection(exc):
                    self._block_exit(symbol, session)
                    summary.events.append(
                        LoopEvent("exit_blocked", symbol, f"{session} rejected flatten ({_error_summary(exc)}); {self._exit_retry_note(session)}")
                    )
                    continue
                raise
            summary.exits.append(order)
            self._exit_retry.pop(symbol, None)
            self._exit_blocked.pop(symbol, None)
            summary.events.append(LoopEvent(plan.exit_trigger if plan and plan.exit_trigger else "eod_flatten", symbol, detail))
            self._track_exit(symbol, order, side, submitted_quantity, summary)
            self._flattened.add(symbol)

    @staticmethod
    def _ongoing_cancel(error: Exception) -> bool:
        return MonitorLoop._is_deterministic_rejection(error) and "ongoing cancellation" in str(error).lower()

    def _defer_exit(self, symbol: str, reason: str, summary: LoopSummary) -> None:
        delay = min(15, max(2, self._exit_retry.get(symbol, (0, 0))[1] * 2))
        if self._near_close():
            # Recheck acknowledgements promptly. Placement cooldowns and
            # separate cancellation resend limits still constrain writes.
            delay = 2
        self._exit_retry[symbol] = (self._now().timestamp() + delay, delay)
        summary.events.append(LoopEvent("exit_reconciliation_wait", symbol, f"{reason}; recheck in {delay}s"))

    def _block_exit(self, symbol: str, session: str) -> None:
        self._exit_blocked[symbol] = session
        self._exit_blocked_at[symbol] = self._now().timestamp()

    def _blocked_exit_expires(self, session: str) -> bool:
        return self.config.daily_peak_mode and session == "CORE"

    def _near_close(self, lead_seconds: float = 0.0) -> bool:
        if not self.config.timed_trailing_mode:
            return False
        now = self._now().astimezone(EASTERN)
        session = get_trading_session(now.date())
        return session is not None and session.exit_time - timedelta(seconds=lead_seconds) <= now < session.market_close

    def _exit_retry_note(self, session: str) -> str:
        return f"will retry in {EXIT_BLOCK_RETRY_SECONDS:.0f}s" if self._blocked_exit_expires(session) else "will retry next session"

    def _exit_is_blocked(self, symbol: str, session: str) -> bool:
        """A definite rejection blocks exits for the rest of that session. A regular-hours limit exit is
        retried after a cool-down instead, so one rejected price cannot also block the closing-minute exit."""
        if self._exit_blocked.get(symbol) != session:
            return False
        if self._blocked_exit_expires(session):
            blocked_at = self._exit_blocked_at.get(symbol)
            if blocked_at is None or self._now().timestamp() - blocked_at >= EXIT_BLOCK_RETRY_SECONDS:
                self._exit_blocked.pop(symbol, None)
                self._exit_blocked_at.pop(symbol, None)
                return False
        return True

    def _overdue_symbols(self, day: date) -> set[str]:
        return {symbol for symbol, plan in self.exit_plans.items()
                if plan.opened_day is not None and date.fromisoformat(plan.opened_day) < day}

    def _persist_plans(self) -> None:
        if self.state_store is not None:
            self.state_store.save(self.exit_plans)

    def _peak_review_events(self, summary: LoopSummary, reviews: list[dict[str, Any]]) -> None:
        """Batch reviews of the peak study; every miss is investigated against the extreme it was meant to catch."""
        for review in reviews:
            strategy = review["strategy"]
            before, after = review["sensitivity_before"], review["sensitivity"]
            if review["wins"] >= 4:
                change = f"unchanged at {after:+d}"
            elif after != before:
                change = f"{before:+d} -> {after:+d} ({'earlier' if after > before else 'later'} exits, persistent)"
            elif review["at_limit"]:
                change = f"already at the {after:+d} limit; the investigations below name what to fix"
            else:
                change = f"unchanged at {after:+d} (no timing evidence)"
            summary.events.append(LoopEvent(
                f"{strategy}_peak_review", "account",
                f"{review['wins']}/5 peak hits; target=4/5; detector_triggers={review['detector_triggers']}; "
                f"hits_on_detector_trigger={review['detector_hits']}; early={review['early']}; late={review['late']}; "
                f"sensitivity {change}",
            ))
            if review["wins"] >= 4:
                continue
            for miss in review.get("misses", ()):
                extreme = "low" if miss["direction"] == "short" else "high"
                reason = miss.get("reason")
                if reason == "unclosed_at_close":
                    detail = "still open at the close; the exit did not fill inside the window"
                elif reason == "closed_on_a_later_day":
                    detail = "closed on a later day, outside the peak window"
                else:
                    timing = {"early": "the price kept running after the exit",
                              "late": "the extreme had already passed before the exit"}.get(miss.get("timing"), "timing unknown")
                    detail = (f"exited {float(miss['distance_percent']):.2f}% from the {extreme} "
                              f"(band {float(miss['allowed_percent']):.2f}%); {timing}")
                summary.events.append(LoopEvent(
                    f"{strategy}_peak_investigation", miss["symbol"],
                    f"{miss['direction']}: {detail}; trigger={miss.get('exit_trigger') or 'unknown'}",
                ))

    def _review_peaks(self, summary: LoopSummary) -> None:
        """Grade every daily trade, main and fallback, against the best price reached after its entry."""
        from .orderflow import minute_extremes

        store = self.performance_store
        daily = store.data["daily_reviews"] if store is not None else None
        if store is None or daily is None:
            return
        now = self._now().astimezone(EASTERN)
        tolerance = self.config.peak_review_tolerance_percent
        for trade in list(store.data["active"].values()):
            if trade["trade_id"] in daily["peak_results"]:
                continue
            reviews = store.record_missed_peak(trade, now, tolerance)
            result = daily["peak_results"].get(trade["trade_id"])
            if result is not None:
                summary.events.append(LoopEvent(
                    "peak_window_missed", trade["symbol"],
                    "still open at the close: peak miss recorded; the exit order keeps working"))
                summary.events.append(LoopEvent(
                    f"{result['strategy']}_peak_result", trade["symbol"],
                    "peak=miss; on_time=False; unclosed_at_close; realized P&L unchanged"))
                self._peak_review_events(summary, reviews)
        if not isinstance(self.broker, WebullSandboxBroker) or self.broker.session is None:
            return
        pending = []
        for trade in [*store.data["trades"][daily["trade_offset"]:], *store.data["active"].values()]:
            if not trade.get("daily_peak"):
                continue
            result = daily["peak_results"].get(trade["trade_id"], {})
            if not ((not result and trade.get("closed_at"))
                    or (result.get("reason") == "unclosed_at_close" and not result.get("high_at"))):
                continue
            day = datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN).date()
            session = get_trading_session(day)
            if session is not None and now >= session.market_close:
                pending.append((trade, day))
        clock = time.monotonic()
        if not pending or (self._peak_review_at is not None and clock - self._peak_review_at < PEAK_REVIEW_RETRY_SECONDS):
            return
        self._peak_review_at = clock
        offset = self._peak_review_offset % len(pending)
        rotated = pending[offset:] + pending[:offset]
        self._peak_review_offset = (offset + min(PEAK_REVIEWS_PER_PASS, len(pending))) % len(pending)
        for trade, day in rotated[:PEAK_REVIEWS_PER_PASS]:
            symbol = trade["symbol"]
            try:
                extrema = minute_extremes(self.broker, symbol, day, since=datetime.fromisoformat(trade["opened_at"]))
            except Exception as error:
                if is_rate_limit_error(error):
                    raise
                summary.events.append(LoopEvent("peak_review_wait", symbol,
                                                f"post-entry M1 bars failed ({_error_summary(error)}); grade unchanged"))
                continue
            if extrema is None:
                summary.events.append(LoopEvent("peak_review_wait", symbol,
                                                "validated post-entry M1 bars unavailable; grade unchanged"))
                continue
            prior = trade["trade_id"] in daily["peak_results"]
            extreme_at = extrema.low_at if trade["direction"] == "short" else extrema.high_at
            reviews = [] if prior else store.grade_peak(
                trade, now, extrema.high, extrema.low, tolerance, self.config.peak_review_range_fraction,
                extreme_at=extreme_at)
            result = daily["peak_results"].get(trade["trade_id"])
            if result is None:
                summary.events.append(LoopEvent("peak_review_wait", symbol,
                                                "exit fill outside the reported post-entry range; left ungraded"))
                continue
            result.update(high=str(extrema.high), low=str(extrema.low), high_at=extrema.high_at.isoformat(),
                          low_at=extrema.low_at.isoformat())
            store.save()
            summary.events.append(LoopEvent(
                "peak_bar_extremes", symbol,
                f"M1 high={extrema.high} at {result['high_at']}; low={extrema.low} at {result['low_at']}; "
                "trade bars, not executable quotes"))
            if prior:
                continue
            # A trade that closed on a later day was never judged against its own session, so it has no distance.
            judged = (f"distance={result['distance_percent']}%; band={result['allowed_percent']}%"
                      if "distance_percent" in result else result["reason"])
            summary.events.append(LoopEvent(
                f"{result['strategy']}_peak_result", symbol,
                f"peak={'hit' if result['win'] else 'miss'}; timing={result['timing']}; "
                f"trigger={result['exit_trigger']}; on_time={result['on_time']}; "
                f"{judged}; high={result['high']}; low={result['low']}"))
            self._peak_review_events(summary, reviews)

    def _review_top_movers(self, summary: LoopSummary) -> None:
        """Archive each day's final Top Gainer/Loser lists, then grade main trades against them."""
        if self.mover_archive is None or not isinstance(self.broker, WebullSandboxBroker) or self.broker.session is None:
            return
        clock = time.monotonic()
        if self._mover_review_at is not None and clock - self._mover_review_at < 300:
            return
        self._mover_review_at = clock
        from .topmovers import (
            TOP_RANK, capturable_day, capture_closed, grade_trade, investigation_text, placement_text, trade_day,
        )

        now = self._now()
        store = self.performance_store
        store.ensure_top_movers(now)
        day = capturable_day(now)
        if day is not None and self.mover_archive.load(day) is None:
            try:
                captured = self.mover_archive.capture(self.broker, now)
            except Exception as error:
                if is_rate_limit_error(error):
                    raise
                summary.events.append(LoopEvent(
                    "top_mover_capture_wait", "market",
                    f"{day.isoformat()} final lists not archived yet ({type(error).__name__}: {error}); retrying in 5 minutes",
                ))
            else:
                if captured is not None:
                    summary.events.append(LoopEvent("top_mover_capture", "market",
                                                    f"archived final Top Gainer/Loser lists for {captured.isoformat()}"))
        for trade in store.top_mover_pending():
            day = trade_day(trade)
            lists = self.mover_archive.load(day)
            if lists is None:
                if not capture_closed(day, now):
                    continue
                result = {"status": "unavailable", "best_rank": None, "reason": "final lists were never archived"}
            else:
                result = grade_trade(trade, lists)
            reviews = store.record_top_mover(trade, result, now)
            if result["status"] == "unavailable":
                summary.events.append(LoopEvent("top_mover_unavailable", trade["symbol"],
                                                f"{day.isoformat()} {result['reason']}; excluded from the 4/5 reviews"))
            else:
                side = "Top Gainer" if result["side"] == "gainers" else "Top Loser"
                where = placement_text(result)
                summary.events.append(LoopEvent("top_mover_result", trade["symbol"],
                                                f"{trade['direction']} {day.isoformat()}: $1-$20-start {side} list {'hit' if result['on_list'] else 'miss'} ({where})"))
                summary.events.append(LoopEvent("top3_mover_result", trade["symbol"],
                                                f"{trade['direction']} {day.isoformat()}: $1-$20-start {side} top {TOP_RANK} {'hit' if result['top3'] else 'miss'} ({where})"))
            for review in reviews:
                kind = "top_mover" if review["kind"] == "list" else "top3_mover"
                listed = "finished on their Top Gainer/Loser list" if review["kind"] == "list" else f"finished top {TOP_RANK} on their list"
                summary.events.append(LoopEvent(
                    f"{kind}_review", "account",
                    f"{review['wins']}/5 main trades {listed}; target 4/5; level {review['level']}/4 (persistent); "
                    f"symbols={','.join(review['symbols'])} ranks={review['ranks']}",
                ))
                if review["wins"] < 4:
                    for line in review["investigation"]:
                        summary.events.append(LoopEvent(f"{kind}_investigation", line["symbol"], investigation_text(line, review)))

    def _stop_at_protection(self, quote: Quote, summary: LoopSummary) -> bool:
        """A touch ends additions. Only broker fills settle the existing shares."""
        if not self.config.timed_trailing_mode or not self.config.full_account_allocation:
            return False
        allocation = self.performance_store.data.get("allocation")
        if not allocation or allocation["symbol"] != quote.symbol:
            return False
        legs = self._protection_orders(quote.symbol)
        stops = [o.stop_price for o in legs if o.stop_price is not None]
        targets = [o.limit_price for o in legs if o.leg == TAKE_PROFIT_LEG and o.limit_price is not None]
        short = allocation["side"] == OrderSide.SHORT.value
        boundary = allocation_boundary(quote, short, stops, targets)
        if any(o.stop_triggered for o in legs):
            boundary = "stop"
        if boundary is None:
            return False
        self._stop_allocation(summary, f"existing broker {boundary} reached; no further entries")
        return True

    def _stop_allocation(self, summary: LoopSummary, reason: str) -> None:
        allocation = self.performance_store.data.get("allocation") if self.performance_store else None
        if allocation is not None:
            trade = self.performance_store.data["active"].get(allocation["symbol"])
            if trade is not None:
                trade["allocation_stop_reason"] = reason
            self._allocation_event(allocation, summary, "allocation_stopped", reason)
            self._allocation_wait_report = None
            self.performance_store.data["allocation"] = None
            self.performance_store.save()

    @staticmethod
    def _allocation_totals(budget: Decimal, trade: dict | None) -> str:
        filled = Decimal(trade["entry_notional"]) if trade else Decimal(0)
        shares = trade["entry_quantity"] if trade else 0
        chunks = trade.get("entry_chunks", "unknown") if trade else 0
        return (f"starting buying power=${budget:.2f}; priced fills=${filled:.2f}; "
                f"unused starting budget=${max(0, budget-filled):.2f}; shares={shares}; "
                f"filled orders={chunks}; used={filled * 100 / budget:.4f}%")

    def _allocation_event(self, allocation: dict, summary: LoopSummary, kind: str, reason: str) -> None:
        now = self._now()
        if kind == "allocation_wait":
            last = self._allocation_wait_report
            if last and last[0] == reason and now.timestamp() - last[1] < 60:
                return
            self._allocation_wait_report = (reason, now.timestamp())
        trade = self.performance_store.data["active"].get(allocation["symbol"])
        totals = self._allocation_totals(Decimal(allocation["budget"]), trade)
        age = (f"{int((now - datetime.fromisoformat(allocation['started_at'])).total_seconds())}s"
               if allocation.get("started_at") else "unknown")
        summary.events.append(LoopEvent(kind, allocation["symbol"], f"{reason}; {totals}; campaign age={age}"))

    def _campaign(self, order: PaperOrder, fallback: bool, account_value: float | None) -> dict:
        campaign = {
            "symbol": order.symbol, "side": order.side.value, "fallback": fallback,
            "budget": str(account_value),
            "key": self.performance_store.key(order), "quantity": order.quantity,
            "started_at": (self._decision_time or self._now()).isoformat(),
            **({"chunk_limit": self._chunk_limit(order.symbol),
                "entry_reduced": self.entry_reduced(order.symbol, order.side)} if self.config.timed_trailing_mode else {}),
        }
        if self.config.timed_trailing_mode and self._entry_quote and self._entry_quote.asof:
            campaign["last_depth_at"] = self._entry_quote.asof.isoformat()
        signals = self._entry_signals
        if (signals and signals["symbol"] == order.symbol and (signals["tier"] == "fallback") == fallback
                and signals["side"] == ("short" if order.side == OrderSide.SHORT else "long")):
            campaign["entry_signals"] = signals
        if fallback and self._selected_fallback and self._selected_fallback.symbol == order.symbol:
            anchor = self._selected_fallback.price_anchor()
            if anchor is not None:
                campaign["fallback_anchor"] = str(anchor)
        return campaign

    def _begin_allocation(self, order: PaperOrder, fallback: bool, account_value: float | None, summary: LoopSummary) -> None:
        if not self.config.full_account_allocation:
            return
        campaign = self._campaign(order, fallback, account_value)
        self.performance_store.data["allocation"] = campaign
        self.performance_store.save()
        self._allocation_event(campaign, summary, "allocation_started", "entry submitted")

    def _maybe_allocate(self, positions: dict[str, Position], summary: LoopSummary) -> None:
        if self.performance_store is None:
            raise RuntimeError("full allocation requires the persistent ledger")
        allocation = self.performance_store.data.get("allocation")
        if allocation is None:
            return
        symbol = allocation["symbol"]
        plan = self.exit_plans.get(symbol)
        if self.performance_store.data["paused"]:
            self._stop_allocation(summary, "ledger reconciliation pause")
            return
        side = OrderSide(allocation["side"])
        if not self.allow_entries or not self._entry_order_open(symbol, side):
            self._stop_allocation(summary, "observation mode" if not self.allow_entries else "entry window closed")
            return
        if self.config.timed_trailing_mode and allocation.get("started_at"):
            started = datetime.fromisoformat(allocation["started_at"]).astimezone(EASTERN)
            valid_start = (fallback_entry(started) if allocation["fallback"] else
                           opening_entry(started, reduced=allocation.get("entry_reduced") is True))
            if started.date() != self._now().astimezone(EASTERN).date() or not valid_start:
                self._stop_allocation(summary, "allocation not started in today's entry window")
                return
        if symbol in self._pending_exits or (plan and plan.liquidation_requested):
            self._stop_allocation(summary, "liquidation requested")
            return
        fallback = allocation["fallback"] is True
        if self.config.native_stop_orders and symbol not in self._protected_symbols:
            self._allocation_event(allocation, summary, "allocation_wait", "awaiting broker stop-loss coverage of the priced fills")
            return
        if self.config.timed_trailing_mode and symbol not in self._target_symbols:
            self._stop_allocation(summary, "broker take-profit coverage unavailable; retaining existing protection")
            return
        if any(order["role"] != "PROTECTION" for order in self.performance_store.data["orders"].values()) or self._pending_limit is not None:
            self._allocation_event(allocation, summary, "allocation_wait", "awaiting priced fills/order reconciliation")
            return
        checkpoint = self.performance_store.data["fills"].get(allocation["key"])
        if checkpoint is None or checkpoint["quantity"] != allocation["quantity"]:
            self._stop_allocation(summary, "previous chunk did not complete with priced fills")
            return
        trade = self.performance_store.data["active"].get(symbol)
        position = positions.get(symbol)
        if trade is None or trade["exit_quantity"]:
            self._stop_allocation(summary, "trade is closing or no longer active")
            return
        if position is None or abs(position.quantity) != trade["entry_quantity"]:
            self._allocation_event(allocation, summary, "allocation_wait", "position and priced fills not reconciled")
            return
        if any(other != symbol and held.quantity for other, held in positions.items()):
            self._stop_allocation(summary, "another position exists")
            return
        if not self._spread_ok_at_entry(symbol, summary, max_spread=self._entry_spread_cap(fallback),
                                        cohort_quote=self._held_quotes.get(symbol), stage="allocation"):
            if self.performance_store.data.get("allocation"):
                self._allocation_event(allocation, summary, "allocation_wait", summary.events[-1].kind)
            return
        direction = "short" if side is OrderSide.SHORT else "long"
        if not fallback:
            self._observe_alternate_trends(symbol, allocation=True)
        if fallback and self.config.daily_peak_mode:
            if not self._fallback_direction_valid(symbol, self._entry_quote, summary):
                self._stop_allocation(summary, "fallback setup no longer valid")
                return
        elif fallback and self.config.paradox_fallback:
            if not self._paradox_tape_ok(symbol, direction, summary):
                self._stop_allocation(summary, "fallback tape guard rejected further allocation")
                return
        elif not self._entry_gates_pass(symbol, direction, summary):
            self._stop_allocation(summary, "entry tape guard rejected further allocation")
            return
        account_value = self._account_value()
        quote = self._entry_quote
        if account_value is None or quote is None:
            self._allocation_event(allocation, summary, "allocation_wait", "buying power or executable quote unavailable")
            return
        touch = quote.ask
        from .risk import allocation_quantity

        power = Decimal(str(account_value))
        remaining = power
        if side is OrderSide.SHORT or self.config.timed_trailing_mode:
            remaining = min(power, Decimal(str(allocation["budget"])) - Decimal(str(trade["entry_notional"])))
        quantity = allocation_quantity(power, touch, remaining,
                                       OrderType.MARKET if self.config.timed_trailing_mode else OrderType.LIMIT)
        if quantity < 1:
            self._stop_allocation(summary, f"deployable remainder ${max(Decimal('0'), remaining)} cannot fund another whole share")
            return
        try:
            session = self._exit_trading_session(symbol)
            order_type, limit_price = self._entry_terms(symbol, side)
            order = self._submit_execution_order(symbol, side, quantity, order_type, summary,
                                                 trading_session=session,
                                                 entry=True, fallback=fallback,
                                                 entry_profile=trade.get("entry_profile"),
                                                 limit_price=limit_price)
        except ValueError as error:
            if self.performance_store.data.get("allocation"):
                self._allocation_event(allocation, summary, "allocation_wait", str(error))
            return
        except Exception as error:
            if self._is_deterministic_rejection(error):
                self._stop_allocation(summary, f"platform rejected next chunk: {_error_summary(error)}")
                return
            raise
        self._entry_order_ids.add(order.order_id)
        self.performance_store.track_order(order, "ENTRY", fallback=allocation["fallback"],
                                           entry_profile=trade.get("entry_profile"), overnight_hold=trade.get("overnight_hold") is True)
        allocation["key"] = self.performance_store.key(order)
        allocation["quantity"] = order.quantity
        if self.config.timed_trailing_mode and self._entry_quote and self._entry_quote.asof:
            allocation["last_depth_at"] = self._entry_quote.asof.isoformat()
        self.performance_store.save()
        self._pending_entry = symbol
        self._pending_limit = {"order_id": order.order_id, "symbol": symbol, "side": side,
                               "quantity": order.quantity, "polls": 0}
        summary.entries.append(order)
        self._allocation_event(allocation, summary, "allocation_chunk", f"submitted {order.quantity}; awaiting priced fills")

    def _snapshot_time(self) -> datetime:
        """Clock used to validate discovery inputs, distinct from the later order check in replay."""
        return self._now()

    def _maybe_enter(self, summary: LoopSummary) -> None:
        if self.performance_store is not None and self.performance_store.data.get("allocation") is not None:
            return
        if self.performance_store is not None and self.performance_store.data["paused"]:
            summary.events.append(LoopEvent("trade_review_paused", "account", self.performance_store.data.get("pause_reason", "performance reconciliation required")))
            return
        if self.performance_store is not None and self.performance_store.data["active"]:
            summary.events.append(LoopEvent("trade_reconciliation_wait", "account", "recorded trade not closed; no new entry"))
            return
        if not self._scan_open() or self._in_entry_cooldown():
            return
        if self._daily_trade_limit_reached(summary):
            return
        if self.config.timed_trailing_mode:
            now = self._now().astimezone(EASTERN)
            session = get_trading_session(now.date())
            if session and now < session.market_open:
                # Leave the last seconds free of slow discovery and confirmation requests.
                if isinstance(self.broker, WebullSandboxBroker) and (
                        (session.market_open - now).total_seconds() <= 12 or not self.broker.depth_available(reserve=19)):
                    return
                self._opening_pick = None
            elif self._opening_pick is not None and opening_entry(now) and self._market_open():
                prepared = self._opening_pick
                stamp, pick, roster = prepared
                self._opening_pick = None
                symbol = pick.candidate.snapshot.symbol
                if 0 <= (now - stamp).total_seconds() <= 60 and symbol not in self._entry_blocked:
                    self._scan_started_preopen = False
                    # The pre-open signal scores belong to their earlier M5 window, not this poll.
                    from .selection_signals import without_signals
                    self._record([without_signals(snapshot) for snapshot in roster],
                                 prepared=(self._shadow_scan_at or stamp, roster))
                    summary.events.append(LoopEvent("opening_pick", symbol, "rechecking confirmed pre-open pick at CORE open"))
                    before = len(summary.entries)
                    with self._record_selection():
                        self._contenders = {k: dict(v) for k, v in self._prepared_contenders.items()}
                        self._enter((pick, False), summary)
                    if len(summary.entries) != before or not self._market_open():
                        return
                    if (session and self._now() < session.market_open + timedelta(seconds=8)
                            and summary.events[-1].kind == "quote_rejected"):
                        # At the bell Webull may still serve the final premarket book.
                        self._opening_pick = prepared
                        return
            if isinstance(self.broker, WebullSandboxBroker) and not self.broker.depth_available(reserve=self._scan_reserve()):
                summary.events.append(LoopEvent("depth_wait", "scan", "reserving depth for execution and protection"))
                return
        discovery_power = None
        if self.config.account_price_priority or self.config.full_account_allocation:
            buying_power = self._account_value()
            if buying_power is None or not Decimal(str(buying_power)).is_finite() or buying_power <= 0:
                summary.events.append(LoopEvent("sizing_blocked", "account", "current buying power unavailable or zero; no candidate scan"))
                return
            summary.events.append(LoopEvent("account_buying_power", "account", f"current sandbox buying power ${buying_power:,.2f}"))
            discovery_power = buying_power
        self._confirm_budget_used = 0  # fresh deep-check budget each cycle
        today = trading_period_day(self._now()) if self.config.daily_peak_mode else self._now().date()
        if self._entry_blocked_date != today:
            self._entry_blocked.clear()
            self._fallback_quote_offset = 0
            self._entry_blocked_date = today
        # One selection state per market day: confirmations earned before 09:30 carry into the open.
        if self._selection_session != today:
            self._confirmed_last_poll.clear()
            self._main_review.clear()
            self._selection_session = today
        skipped: set[str] = set()
        for _ in range(ENTRY_ATTEMPTS_PER_CYCLE):
            if self.config.timed_trailing_mode and not self._scan_open():
                return
            self._scan_started_preopen = self.config.daily_peak_mode and not self._core_session_open()
            snapshots = [s for s in self._gather_snapshots(discovery_power)
                         if s.symbol not in self._entry_blocked and s.symbol not in skipped]
            if not snapshots:
                self._main_review.clear()
                return
            from .selection_signals import validate, validate_reach, without_reach, without_signals
            # Anchor time-dependent inputs, context and recording to one scan clock.
            # Broker freshness, session windows and submission still use the live clock.
            observed = self._snapshot_time()
            checked = []
            for snapshot in snapshots:
                try:
                    snapshot = validate(snapshot, observed)
                except ValueError as error:
                    summary.events.append(LoopEvent("selection_signal_wait", snapshot.symbol, str(error)))
                    snapshot = without_signals(snapshot)
                try:
                    checked.append(validate_reach(snapshot, observed))
                except ValueError as error:
                    summary.events.append(LoopEvent("reach_evidence_wait", snapshot.symbol, str(error)))
                    checked.append(without_reach(snapshot))
            snapshots = checked
            if self.config.timed_trailing_mode:
                try:
                    self._market_context = self._market_history.observe(
                        snapshots, observed, sectors=self._sectors)
                except Exception as error:
                    self._market_context = {}
                    logging.getLogger("god_help_tradebot").warning("[market_context_gap] %s", type(error).__name__)
            self._record(snapshots, observed=observed)

            fallback_offset = self._fallback_quote_offset
            with self._record_selection():
                self._scan_observed = observed
                try:
                    chosen = self._select_candidate(snapshots, summary)
                finally:
                    self._scan_observed = None
                if chosen is None:
                    if self.config.daily_peak_mode and self._fallback_quote_offset > fallback_offset:
                        continue  # earlier fallback entry: examine the next page of the pool this poll
                    return
                if self._scan_started_preopen and self._core_session_open():
                    return  # the opening decision needs the regular session's roster
                if not self._market_open():
                    if self.config.timed_trailing_mode:
                        if not self._scan_started_preopen or chosen[1]:
                            return
                        self._opening_pick = (min(now, observed), chosen[0], snapshots)
                        self._prepared_contenders = self._contenders
                    self._arm_prepop(chosen, today, summary)
                    return
                blocked, entries, events = len(self._entry_blocked), len(summary.entries), len(summary.events)
                self._enter(chosen, summary)
            if len(summary.entries) > entries:
                return
            if any(e.kind in {"spread_rejected", "quote_rejected", "entry_price_rejected", "entry_quote_wait", "sizing_blocked", "direction_reversed"}
                   for e in summary.events[events:]):
                skipped.add(chosen[0].candidate.snapshot.symbol)
            elif len(self._entry_blocked) == blocked:
                return

    def _arm_prepop(self, chosen: tuple[ProfiledCandidate, bool], today: date, summary: LoopSummary) -> None:
        """Before the open the scan runs and confirms, but no order is placed; log each new pick once."""
        profiled, _ = chosen
        symbol = profiled.candidate.snapshot.symbol
        side = "short" if profiled.profile in ("fade", "loser") else "long"
        if self._armed_pick == (today, symbol, side):
            return
        self._armed_pick = (today, symbol, side)
        summary.events.append(LoopEvent(
            "prepop_armed", symbol,
            f"{side} [{profiled.profile}] confirmed pre-open (score {profiled.candidate.score}); order waits for the 09:30 open",
        ))

    def _daily_trade_limit_reached(self, summary: LoopSummary) -> bool:
        """Count main and fallback entries opened on the current Eastern market day."""
        limit = self.config.max_trades_per_day
        if not self.config.daily_peak_mode or limit <= 0 or self.performance_store is None:
            return False
        today = trading_period_day(self._now())
        data = self.performance_store.data
        opened = sum(
            (date.fromisoformat(trade["submitted_session"]) if trade.get("submitted_session")
             else trading_period_day(datetime.fromisoformat(trade["opened_at"]))) == today
            for trade in [*data["trades"], *data["active"].values()]
        )
        if opened < limit:
            return False
        if self._daily_limit_reported != today:
            self._daily_limit_reported = today
            summary.events.append(LoopEvent(
                "daily_trade_limit", "account",
                f"{opened} trade(s) opened on {today.isoformat()} (limit {limit}); "
                "next entry no earlier than the next market day's pre-open scan",
            ))
        return True

    def _record(self, snapshots: list[MarketSnapshot], *,
                observed: datetime | None = None,
                prepared: tuple[datetime, list[MarketSnapshot]] | None = None) -> None:
        """Persist this cycle's decision data for later study (best effort)."""
        if self.recorder is None:
            return
        if (self.config.timed_trailing_mode and self.performance_store is not None
                and hasattr(self.recorder, "record_review_seed")):
            try:
                self.recorder.record_review_seed(observed or self._now(), self.performance_store, self._base_confirmation_score)
            except (OSError, TypeError, ValueError) as error:
                logging.getLogger("god_help_tradebot").warning("[recording_gap] review seed: %s", type(error).__name__)
        quotes = [
            Quote(s.symbol, Decimal(str(s.bid)), Decimal(str(s.ask)), Decimal(str(s.price)))
            for s in snapshots if s.live_quote_available
        ]
        # Put actual main contenders first in the bounded counterfactual watch, not alphabetical discovery rows.
        if (self.config.timed_trailing_mode and hasattr(self.recorder, "watched")
                and opening_scan(self._now(), self.config.scan_lead_minutes)):
            ranked = self._ranked_profiles(snapshots)
            work = [(item.candidate.snapshot.symbol, item.profile) for item in ranked]
            priority = {symbol: i for i, (symbol, _) in enumerate(self._research_cohort(work))}
            for symbol, _ in work:
                priority.setdefault(symbol, len(priority))
            watched = sorted(snapshots, key=lambda row: priority.get(row.symbol, len(priority)))
            self._record_step(watched, quotes, observed)
            shadow = getattr(self.recorder, "shadow", None)
            if shadow is not None and self._scan_started_preopen:
                self._shadow_scan_at = observed or self._now()
                if hasattr(shadow, "prefetch"):
                    try:
                        shadow.prefetch(self._shadow_scan_at, watched)
                    except Exception as error:
                        logging.getLogger("god_help_tradebot").warning("[shadow_gap] prefetch: %s", type(error).__name__)
            elif shadow is not None:
                try:
                    when = self._now()
                    observed, roster = prepared or (observed or when, snapshots)
                    nominations = self._ranked_profiles(roster) if prepared else ranked
                    shadow.observe(when, observed, nominations, roster, self.config)
                    if hasattr(shadow, "expand"):
                        shadow.expand(when, observed, "main", nominations, self._market_context)
                except Exception as error:
                    logging.getLogger("god_help_tradebot").warning(
                        "[shadow_gap] roster unavailable (%s)", type(error).__name__)
        else:
            self._record_step(snapshots, quotes, observed)

    @contextmanager
    def _record_selection(self, *, allocation: bool = False) -> Iterator[None]:
        """Keep all checks through the final submission together, never as later fill opportunities."""
        if self.config.timed_trailing_mode and hasattr(self.recorder, "record_selection"):
            self._decision_books = {}
            self._decision_stages = []
            self._alternative_trends = {}
            self._primed_stages = []
            self._entry_choice = None
            self._entry_sizing = None
            self._contenders = {}
            self._contest_tier = "allocation" if allocation else "main"
            self._decision_checks = {}
            self._decision_time = None
            self._rejected_sizes = {}
            self._decision_entry = None
            self._borrow_denied = set()
        try:
            yield
        finally:
            self._cohort_trends.clear()
            books, self._decision_books = self._decision_books, None
            if books is not None and self.recorder is not None and (not allocation or books or self._decision_checks):
                try:
                    when = self._decision_time or self._now()
                    if self._primed_stages:
                        from .execution_evidence import ENTRY_CHAIN_SECONDS, fresh
                        # Priming precedes every actual rank/validate/submit.
                        # A later real check for the same name takes precedence.
                        checked = {r["symbol"] for r in self._decision_stages if r["stage"] == "rank"}
                        self._decision_stages[:0] = [
                            row for seen, row in self._primed_stages
                            if row["symbol"] not in checked and fresh(seen, when, ENTRY_CHAIN_SECONDS)]
                    payload = {"version": 1, "stages": self._decision_stages, "entry": self._entry_choice,
                               "tier": self._contest_tier, "contenders": list(self._contenders.values())}
                    if not allocation and self._quality_scan:
                        payload["quality"] = self._quality_scan
                    if self._entry_sizing is not None:
                        payload["sizing"] = self._entry_sizing
                    if not allocation and self._entry_choice and self._entry_signals:
                        payload["entry_signals"] = self._entry_signals
                    if self._alternative_trends:
                        # A late background result cannot mutate the finished decision.
                        payload["ranking_trends"] = self._alternative_trends.copy()
                    self.recorder.record_selection(when, list(books.values()), self._decision_checks,
                                                   self._rejected_sizes, allocation=allocation,
                                                   submitted=self._decision_entry, borrow_denied=self._borrow_denied,
                                                   decision_trace=payload)
                    shadow = getattr(self.recorder, "shadow", None)
                    if not allocation and hasattr(shadow, "decision"):
                        try:
                            shadow.decision(when, payload)
                        except Exception as error:
                            logging.getLogger("god_help_tradebot").warning(
                                "[shadow_gap] decision coverage: %s", type(error).__name__)
                except (OSError, TypeError, ValueError) as error:
                    logging.getLogger("god_help_tradebot").warning(
                        "[recording_gap] selection inputs: %s", type(error).__name__)

    def quality_review(self):
        return self._quality.report()

    def _describe_choice(self, tier, pick, side, observed, preferred, assessment=None):
        self._entry_signals = None
        if self.config.timed_trailing_mode:
            try:
                from .adaptive_runtime import describe
                self._entry_signals = describe(self.config, tier, pick, side, observed or self._snapshot_time(),
                                               preferred=preferred, context=self._market_context)
                if self._entry_signals and assessment:
                    self._entry_signals["quality"] = assessment
            except Exception as error:
                # Missing diagnostics cannot veto an approved entry or affect exits.
                logging.getLogger("god_help_tradebot").warning("[entry_signals_gap] %s", type(error).__name__)

    def _record_ranking(self, when, tier, arm, winner, incumbent, summary):
        """One usable score per tier and session. Retain the first actual switch when one occurs."""
        key = when.astimezone(EASTERN).date().isoformat(), tier
        row = (*key, arm, winner, incumbent)
        # Decisions arrive chronologically. At most two rows for a date,
        # bounded across long-running services and the 180-session replay.
        for pos, previous in enumerate(reversed(self.ranking_decisions[-2:]), 1):
            if previous[:2] == key:
                if previous[3] != previous[4] or winner == incumbent:
                    return
                self.ranking_decisions[-pos] = row
                break
        else:
            self.ranking_decisions.append(row)
            del self.ranking_decisions[:-512]
        summary.events.append(LoopEvent("finalist_ranking", winner,
                                        f"{tier} arm={'ABCDEFGHI'[arm]} original_leader={incumbent}"))

    def _comparison_roster(self, ranked, tier):
        """Keep the first three distinct names per side in pre-check order. No extra broker requests."""
        if self._decision_books is None:
            return
        self._contest_tier = tier
        counts = {"long": 0, "short": 0}
        for rank, (symbol, profile, side) in enumerate(ranked, 1):
            if (symbol, profile) in self._contenders or counts[side] >= 3:
                continue
            if any(r["symbol"] == symbol and r["side"] == side for r in self._contenders.values()):
                continue
            counts[side] += 1
            self._contenders[symbol, profile] = dict(symbol=symbol, profile=profile, side=side, rank=rank,
                                                     side_rank=counts[side], status="not_examined")
            if min(counts.values()) >= 3:
                break

    def _note_candidate(self, key, status):
        if self._decision_books is not None and key in self._contenders:
            self._contenders[key]["status"] = status

    def _record_quotes(self, quotes: list[Quote]) -> None:
        """Persist live quotes for held positions (best effort)."""
        if self.campaign_paths is not None and self.campaign_paths.current:
            try:
                received = self._now()
                for quote in quotes:
                    self.campaign_paths.observe(received, quote)
            except Exception as error:
                logging.getLogger("god_help_tradebot").warning("[recording_gap] path mark: %s", type(error).__name__)
        shadow = getattr(self.recorder, "shadow", None)
        if shadow is not None and hasattr(shadow, "books"):
            try:
                shadow.books(self._now(), quotes)
            except Exception as error:
                logging.getLogger("god_help_tradebot").warning("[shadow_gap] fallback books: %s", type(error).__name__)
        if self._decision_books is not None:
            self._decision_books.update((quote.symbol, quote) for quote in quotes)
            return
        self._record_step([], quotes)

    def _record_step(self, snapshots: list[MarketSnapshot], quotes: list[Quote],
                     observed: datetime | None = None) -> None:
        if self.recorder is None:
            return
        try:
            now = observed or self._now()
            peak_inputs = {q.symbol: self._peak_inputs[q.symbol] for q in quotes
                           if q.symbol in self._peak_inputs and
                           0 <= now.timestamp() - self._peak_inputs[q.symbol]["asof"] <= 5}
            if peak_inputs:
                self.recorder.record_step(now, snapshots, quotes, peak_inputs=peak_inputs)
            else:
                self.recorder.record_step(now, snapshots, quotes)
        except (OSError, ValueError, TypeError) as error:
            now = time.monotonic()
            if now >= self._next_recording_warning:
                self._next_recording_warning = now + 60
                logging.getLogger("god_help_tradebot").warning(
                    "[recording_gap] %s; observation not recorded; position management continues", type(error).__name__)

    def _gather_snapshots(self, buying_power: float | None = None) -> list[MarketSnapshot]:
        """Combine momentum (gainers), pre-pop (most active), and loser discovery."""
        if self.snapshot_provider is not None:
            return self.snapshot_provider()
        if not isinstance(self.broker, WebullSandboxBroker) or self.broker.session is None:
            return []
        from .autoscreen import DISCOVERY_REFRESH_SECONDS, discover_market_snapshots
        import logging

        scan_time = self._now().astimezone(EASTERN)
        window = (scan_time.date(), equity_order_session(scan_time))
        if (self.config.timed_trailing_mode and opening_entry(scan_time) and self._discovery_window
                and self._discovery_window[0] == scan_time.date() and self._discovery_window[1] != "CORE"
                and self._discovery_at is not None and time.monotonic() - self._discovery_at < 60
                and self._discovery_cache):
            # Once only: rescore the warm roster before making another market-wide request.
            self._discovery_at = None
            return self._discovery_cache
        if (self._discovery_window == window and self._discovery_at is not None
                and time.monotonic() - self._discovery_at < DISCOVERY_REFRESH_SECONDS):
            return self._discovery_cache
        result = discover_market_snapshots(
            self.broker, self.config, allow_shorts=self.allow_shorts,
            quote_offset=self._discovery_offset,
            allow_price_fallback=window[1] == "CORE",
            now=scan_time,
            buying_power=buying_power,
        )
        self._discovery_at = time.monotonic()
        self._discovery_window = window
        self._discovery_offset = result.next_offset
        self._discovery_cache = result.snapshots
        if self.config.daily_peak_mode:
            from .selection_signals import LiveSelectionSignals
            if not hasattr(self, "_selection_signals"):
                self._selection_signals = LiveSelectionSignals()
            self._discovery_cache = self._selection_signals.enrich(self.broker, result.snapshots, self._now(), self.config)
        logging.getLogger("god_help_tradebot").info(
            "[scan_summary] unique=%s price_eligible=%s quote_enriched=%s price_fallback=%s next_offset=%s",
            result.unique_symbols, result.eligible_symbols,
            sum(snapshot.live_quote_available for snapshot in result.snapshots),
            sum(not snapshot.live_quote_available for snapshot in result.snapshots), result.next_offset,
        )
        return self._discovery_cache

    def _quality_order(self, work, ranked, priority, observed, summary):
        """Assess the incumbent even when no three-name challenger can run."""
        from . import candidate_quality, selection_review
        assessments, rows, eligible = {}, [], []
        for key in work:
            item = ranked[key]
            side = "short" if self._profile_side(key[1]) == "bearish" else "long"
            assessment = candidate_quality.main(item.candidate.snapshot, side, observed, self._market_context)
            assessments[key] = assessment
            rows.append((key[0], side, assessment))
            if not assessment["defer"]:
                eligible.append(item)
        if len(eligible) < len(work):
            deferred = list(dict.fromkeys(symbol for symbol, _, q in rows if q["defer"]))
            summary.events.append(LoopEvent(
                "quality_deferred", deferred[0],
                f"{len(deferred)} extended main name(s) consumed measured range without verified acceleration; "
                + ("checking remaining contenders" if eligible else "rescan until scheduled fallback")))

        def score(item):
            key = item.candidate.snapshot.symbol, item.profile
            return selection_review.adjusted(item.candidate.score, assessments[key])

        # Stable ties retain the original order. Restore both mover priorities
        # and carried confirmations above the modified objective.
        if any(q["multiplier"] < 1 for q in assessments.values()):
            eligible = self._apply_mover_levels(sorted(eligible, key=score, reverse=True))
        ordered = sorted(((p.candidate.snapshot.symbol, p.profile) for p in eligible), key=priority)
        self._quality_scan = self._quality.record("main", rows, observed, work[0][0],
                                                  ordered[0][0] if ordered else None)
        return ordered, assessments

    def _select_candidate(
        self,
        snapshots: list[MarketSnapshot],
        summary: LoopSummary,
    ) -> tuple[ProfiledCandidate, bool] | None:
        """Pick the best candidate across profiles; fall back to best-odds if needed.

        Returns (profiled_candidate, is_fallback) or None when nothing qualifies.
        """
        self._selection_budget = None
        self._selected_fallback = None
        self._entry_signals = None
        self._quality_scan = {}
        assessments = {}
        observed = preferred = None
        self._research_confirmations = {}
        self._cohort_quotes: dict[str, Quote] = {}
        self._cohort_trends.clear()
        if self.config.account_price_priority or self.config.full_account_allocation:
            buying_power = self._account_value()
            if buying_power is None or not Decimal(str(buying_power)).is_finite() or buying_power <= 0:
                summary.events.append(LoopEvent("sizing_blocked", "account", "current buying power unavailable"))
                return None
            budget = Decimal(str(buying_power)) * (
                1 if self.config.full_account_allocation and not self.config.timed_trailing_mode else MARKET_ORDER_HEADROOM)
            self._selection_budget = budget
            snapshots = [snapshot for snapshot in snapshots if self.config.accepts_price(snapshot.price)
                         and self.config.accepts_price(snapshot.ask)
                         and self.config.accepts_price(snapshot.bid)
                         and 0 < Decimal(str(snapshot.ask)) <= budget
                         and Decimal(str(snapshot.price)) <= budget]
        today = self._now().astimezone(EASTERN).date().isoformat()
        if self.config.timed_trailing_mode and not self._scan_started_preopen and self._core_session_open():
            observed = self._scan_observed or self._snapshot_time()
            level = self.performance_store.fallback_tightening_level if self.performance_store else 0
            picks = self._fallback_engine.rank(snapshots, observed, self.config, level=level,
                                               allow_shorts=self.allow_shorts)
            shadow = getattr(self.recorder, "shadow", None)
            if shadow is not None and hasattr(shadow, "fallback"):
                try:
                    receipt = self._now()
                    shadow.fallback(receipt, observed, self._fallback_engine.shadow)
                    if hasattr(shadow, "seed"):
                        shadow.seed(observed, snapshots)
                    if hasattr(shadow, "expand"):
                        shadow.expand(receipt, observed, "fallback", picks, self._market_context)
                except Exception as error:
                    logging.getLogger("god_help_tradebot").warning("[shadow_gap] fallback: %s", type(error).__name__)
            if not opening_entry(self._now()):
                if self.config.allow_fallback and fallback_entry(observed) and fallback_entry(self._now()):
                    return self._select_session_fallback(picks, summary, observed=observed)
                return None
        if (not self.config.timed_trailing_mode and self.config.daily_peak_mode
                and self.config.allow_fallback and self._fallback_scan_day == today):
            return self._scan_fallback(snapshots, summary) if self._fallback_window_open() else None
        ranked = {(p.candidate.snapshot.symbol, p.profile): p for p in self._ranked_profiles(snapshots)}
        if self.config.timed_trailing_mode:
            from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
            summary.events.append(LoopEvent(
                "reach_gate", "scan",
                f"{sum(map(reach_ready, snapshots))} of {len(snapshots)} candidates pass the 30% range screen "
                f"(measured {sum(s.reach_rules is not None for s in snapshots)}; prior-session median range >= "
                f"{REACH_MIN_PRIOR_RANGE:g}% and premarket range >= {REACH_MIN_PREMARKET_RANGE:g}%); "
                f"{len(ranked)} main contenders"))
        carried = self._main_review

        def priority(key):
            return key not in carried, (key[0], self._profile_side(key[1])) not in self._confirmed_last_poll

        work = sorted((key for key in ranked if not carried.get(key)), key=priority)
        if self.config.timed_trailing_mode and self.config.paper_mode and work:
            observed = observed or self._scan_observed or self._snapshot_time()
            work, assessments = self._quality_order(work, ranked, priority, observed, summary)
        if self.config.timed_trailing_mode and self.config.main_ranking:
            from .adaptive_runtime import main_choice
            observed = observed or self._scan_observed or self._snapshot_time()
            preferred = main_choice(work, ranked, priority, self.config, observed, self._market_context)
            if preferred is not None:
                self._record_ranking(observed, "main", self.config.main_ranking, preferred[0], work[0][0], summary)
                # Move just this setup. Its confirmation can still fail, in
                # which case the incumbent and every other check remain.
                work.remove(preferred)
                work.insert(0, preferred)
        self._comparison_roster(((symbol, profile, "short" if self._profile_side(profile) == "bearish" else "long")
                                 for symbol, profile in work), "main")
        if (self.config.timed_trailing_mode and self.config.research_enabled and self.recorder is not None
                and isinstance(self.broker, WebullSandboxBroker)):
            self._prime_research_confirmations(self._research_cohort(work))
        examined = {key for key in ranked if carried.get(key)}
        pending: set[tuple[str, str]] = set()
        deferred: set[tuple[str, str]] = set()
        unpriced: set[str] = set()
        for index, key in enumerate(work):
            symbol, profile = key
            profiled = ranked[key]
            if (self.config.timed_trailing_mode and isinstance(self.broker, WebullSandboxBroker)
                    and symbol not in self._cohort_quotes and not self.broker.depth_available(reserve=self._scan_reserve())):
                summary.events.append(LoopEvent("depth_wait", symbol, "reserving depth for execution and protection"))
                return None
            if self._confirm_budget_used >= self.config.max_confirmations_per_cycle:
                deferred.update(work[index:])
                summary.events.append(LoopEvent("confirmation_budget", symbol, f"{len(deferred)} main checks deferred"))
                break
            examined.add(key)
            if self.config.account_price_priority or self.config.full_account_allocation:
                direction = "short" if profiled.profile in ("fade", "loser") else "long"
                if not self._spread_ok_at_entry(symbol, summary, cohort_quote=self._cohort_quotes.get(symbol)):
                    self._note_candidate(key, "book_rejected")
                    if self.config.daily_peak_mode and summary.events and summary.events[-1].kind == "quote_rejected":
                        unpriced.add(symbol)
                        examined.discard(key)
                    continue
                if not self._direction_still_valid(profiled, summary):
                    self._note_candidate(key, "direction_reversed")
                    continue
                if not self._entry_gates_pass(symbol, direction, summary):
                    self._note_candidate(key, "trend_rejected")
                    continue
                if self._entry_quote is not None:
                    if self._entry_quote.ask > budget:
                        self._note_candidate(key, "unaffordable")
                        continue
            direction = self._profile_side(profile)
            if self._passes_confirmation(
                symbol, summary, direction=direction, fast=profile == "prepop", tape=True,
            ):
                self._main_review.clear()
                self._note_candidate(key, "selected")
                self._describe_choice("main", profiled, "short" if direction == "bearish" else "long",
                                      observed, key == preferred, assessments.get(key))
                return profiled, False
            self._note_candidate(key, "confirmation_rejected")
            if (symbol, direction) in self._confirmed_this_poll:
                self._note_candidate(key, "confirmation_pending")
                pending.add(key)
                examined.remove(key)

        if pending or (deferred and (not carried or not deferred.isdisjoint(carried))):
            # Finish this pass before fallback. A rotating feed cannot extend
            # its original roster indefinitely with newly discovered tickers.
            self._main_review = {
                key: key in examined for key in ranked if not carried or key in carried or key in pending
            }
            return None

        self._main_review = dict.fromkeys(deferred, False)
        if not self.config.allow_fallback:
            return None
        if not self._fallback_window_open():
            return None  # the main tier keeps the first fallback_after_minutes of the session to itself
        if deferred or unpriced:
            unchecked_symbols = unpriced | {symbol for symbol, _ in deferred}
            snapshots = [s for s in snapshots if s.symbol not in unchecked_symbols]
        elif self.config.daily_peak_mode:
            if self.performance_store is not None:
                self.performance_store.data["fallback_scan_day"] = today
                self.performance_store.save()
            self._fallback_scan_day = today
            summary.events.append(LoopEvent("fallback_scan_started", "scan",
                                            "main review complete; scanning for an eligible inverse pick until cutoff"))
        return self._scan_fallback(snapshots, summary)

    def _scan_fallback(self, snapshots: list[MarketSnapshot], summary: LoopSummary) -> tuple[ProfiledCandidate, bool] | None:
        chosen = self._best_odds_fallback(snapshots, summary)
        if chosen is None:
            summary.events.append(LoopEvent("fallback_no_pick", "scan", "no eligible fallback after main review"))
        else:
            self._main_review.clear()
        return chosen

    def _paradox_tape_ok(self, symbol: str, direction: str, summary: LoopSummary) -> bool:
        """Never fade a read the tape is actively confirming.

        Paradox shorts stand down on an UP tape (the bullish read isn't weak —
        it's RIGHT, and shorting it is a squeeze waiting to happen). Paradox
        longs stand down on a DOWN tape. Unknown/flat tape is allowed through.
        """
        if not self.config.paradox_trend_guard:
            return True
        if not isinstance(self.broker, WebullSandboxBroker) or self.broker.session is None:
            return True
        from .patterns import trend_direction

        trend = trend_direction(self.broker, symbol)
        if trend is None:
            return True
        blocked = (direction == "short" and trend == "up") or (direction == "long" and trend == "down")
        if blocked:
            summary.events.append(
                LoopEvent(
                    "paradox_tape_blocked",
                    symbol,
                    f"tape is {trend}; the read isn't weak, it's right — stood down",
                )
            )
        return not blocked

    def _select_session_fallback(self, picks: list[FallbackPick], summary: LoopSummary, *, observed: datetime | None = None
                                 ) -> tuple[ProfiledCandidate, bool] | None:
        """Compare fresh books for distinct names. Keep searching if a book cannot trade."""
        if not picks:
            return None
        assessments = {}
        if self.config.timed_trailing_mode and self.config.paper_mode:
            from . import candidate_quality, selection_review
            observed = observed or self._scan_observed or self._snapshot_time()
            # Preserve the original slate in shadow. Apply the same room check
            # before spending depth requests and again to the independent
            # execution score. A discount never compounds on the same score.
            assessments = {(p.symbol, p.profile): candidate_quality.fallback(p, observed, self._market_context)
                           for p in picks}
            picks = sorted(picks, key=lambda p: (p.strategy == "participation",
                           -selection_review.adjusted(p.score, assessments[p.symbol, p.profile])))
        start = self._fallback_quote_offset % len(picks)
        self._comparison_roster(((p.symbol, p.profile, p.side) for p in picks[start:]), "fallback")
        viable = []
        checked = 0
        for pick in picks[start:start + FALLBACK_EXAMINE_LIMIT]:
            if not fallback_entry(self._now()):
                return None
            if isinstance(self.broker, WebullSandboxBroker) and not self.broker.depth_available(reserve=self._scan_reserve()):
                break
            checked += 1
            key = pick.symbol, pick.profile
            if not self._spread_ok_at_entry(pick.symbol, summary, max_spread=self._entry_spread_cap(True)):
                self._note_candidate(key, "book_rejected")
                continue
            book = self._entry_quote
            if book is None or self._selection_budget is not None and book.ask > self._selection_budget:
                self._note_candidate(key, "book_rejected" if book is None else "unaffordable")
                continue
            if not pick.still_valid(book):
                self._note_candidate(key, "direction_reversed")
                summary.events.append(LoopEvent("direction_reversed", pick.symbol, f"{pick.strategy} no longer valid"))
                continue
            self._note_candidate(key, "viable")
            viable.append((pick.execution_score(book, budget=self._selection_budget), pick))
            if len(viable) >= 3:
                break
        self._fallback_quote_offset = 0 if viable or start + checked >= len(picks) else start + checked
        if not viable:
            return None
        def priority(row):
            return row[1].strategy != "participation", row[0]

        if assessments:
            before = max(viable, key=priority)[1].symbol
            rows, rescored = [], []
            for score, pick in viable:
                assessment = assessments[pick.symbol, pick.profile]
                rows.append((pick.symbol, pick.side, assessment))
                rescored.append((selection_review.adjusted(score, assessment), pick))
            # Never veto a fallback, including mandatory participation.
            viable = rescored
            self._quality_scan = self._quality.record("fallback", rows, observed, before,
                                                      max(viable, key=priority)[1].symbol)
        score, winner = max(viable, key=priority)
        preferred = None
        if self.config.fallback_ranking:
            from .adaptive_runtime import fallback_choice
            observed = observed or self._snapshot_time()
            preferred = fallback_choice(viable, self.config, observed, self._market_context)
            if preferred is not None:
                self._record_ranking(observed, "fallback", self.config.fallback_ranking,
                                     preferred[1].symbol, winner.symbol, summary)
                score, winner = preferred
        self._selected_fallback = winner
        self._describe_choice("fallback", winner, winner.side, observed, preferred is not None,
                              assessments.get((winner.symbol, winner.profile)))
        self._note_candidate((winner.symbol, winner.profile), "selected")
        profile = winner.profile
        summary.events.append(LoopEvent("fallback_entry_candidate", winner.symbol,
                                        f"{phase(self._now())} {profile} score={score:.4f} books={len(viable)}"))
        return ProfiledCandidate(RankedCandidate(winner.snapshot, score), profile), True

    def _fallback_direction_valid(self, symbol: str, quote: Quote | None, summary: LoopSummary) -> bool:
        pick = self._selected_fallback
        if not self.config.timed_trailing_mode or quote is None:
            return True
        campaign = self.performance_store.data.get("allocation") if self.performance_store else None
        if campaign and campaign["symbol"] == symbol and "fallback_anchor" in campaign:
            anchor = Decimal(campaign["fallback_anchor"])
            if (quote.bid <= anchor if campaign["side"] == "SHORT" else quote.ask >= anchor):
                return True
        elif not pick or pick.symbol != symbol or pick.still_valid(quote):
            return True
        summary.events.append(LoopEvent("direction_reversed", symbol, "fallback lost its price anchor"))
        return False

    def _fallback_window_open(self) -> bool:
        """Fallback entries wait fallback_after_minutes after the open (and never fire outside order hours)."""
        if self.config.timed_trailing_mode:
            return False  # The separate session contest is the only timed fallback.
        if self.config.daily_peak_mode and (self._scan_started_preopen or not self._market_open()):
            return False
        minutes = self.config.fallback_after_minutes
        if minutes <= 0:
            return True
        now = self._now()
        session = get_trading_session(now.date())
        if session is None:
            return False
        return now >= session.market_open + timedelta(minutes=minutes)

    @staticmethod
    def _profile_side(profile: str) -> str:
        """Bearish profiles (fade/loser) confirm against the mirrored bear stack."""
        return "bearish" if profile in ("fade", "loser") else "bullish"

    def _ranked_profiles(self, snapshots: list[MarketSnapshot]) -> list[ProfiledCandidate]:
        """Rank momentum, pre-pop, and (when enabled) fade and loser candidates.

        Opening selection and offline studies share the two-sided range and direction checks.
        """
        if self.config.timed_trailing_mode:
            return self._apply_mover_levels(rank_opening_profiles(
                snapshots, self.config, allow_shorts=self.allow_shorts))
        combined = [
            ProfiledCandidate(candidate, "momentum")
            for candidate in screen_candidates(snapshots, self.config)
        ] + [
            ProfiledCandidate(candidate, "prepop")
            for candidate in screen_prepop_candidates(snapshots, self.config)
        ]
        if self.allow_shorts:
            combined += [
                ProfiledCandidate(candidate, "fade")
                for candidate in screen_fade_candidates(snapshots, self.config)
            ]
            combined += [
                ProfiledCandidate(candidate, "loser")
                for candidate in screen_loser_candidates(snapshots, self.config)
            ]
        # Pre-pop leads: a coiling stock is worth more than an already-exploded
        # one. Within each profile, the best score wins.
        priority = {"prepop": 0, "momentum": 1, "fade": 2, "loser": 3, "fallback": 9}
        if self.config.highest_score_priority:
            combined.sort(key=lambda item: (-item.candidate.score, priority.get(item.profile, 9), item.candidate.snapshot.symbol))
            return self._apply_mover_levels(combined)
        combined.sort(key=lambda item: (priority.get(item.profile, 9), -item.candidate.score))
        if self.config.account_price_priority:
            combined.sort(key=lambda item: (-item.candidate.snapshot.price, -item.candidate.score, priority.get(item.profile, 9)))
            if self.performance_store is not None and self.performance_store.prioritize_prepop:
                long_profiles = iter(sorted(
                    (item for item in combined if item.profile in ("momentum", "prepop")),
                    key=lambda item: item.profile != "prepop",
                ))
                combined = [next(long_profiles) if item.profile in ("momentum", "prepop") else item for item in combined]
        return self._apply_mover_levels(combined)

    def _apply_mover_levels(self, combined: list[ProfiledCandidate]) -> list[ProfiledCandidate]:
        """Main roster only: tighten by live Top Gainer/Loser rank once a top-mover review is missed."""
        if not self.config.daily_peak_mode or self.performance_store is None:
            return combined
        level_of = getattr(self.performance_store, "top_mover_level", None)
        if not callable(level_of):
            return combined
        list_level, top3_level = level_of("list"), level_of("top3")
        if not list_level and not top3_level:
            return combined
        from .topmovers import apply_mover_levels

        return apply_mover_levels(combined, self._mover_rank, list_level, top3_level)

    @staticmethod
    def _mover_rank(item: ProfiledCandidate) -> int | None:
        """Shorts finish on the losers list and longs on the gainers list, so rank on that list."""
        snapshot = item.candidate.snapshot
        return snapshot.loser_rank if item.profile in ("fade", "loser") else snapshot.gainer_rank

    def _best_odds_fallback(
        self,
        snapshots: list[MarketSnapshot],
        summary: LoopSummary,
    ) -> tuple[ProfiledCandidate, bool] | None:
        """Progressively relax screening gates and take the best-odds survivor.

        Fallback picks are low-conviction BY DEFINITION — every gate just said
        no. Both directions are considered: bullish survivors (momentum) and
        bearish survivors (losers). With paradox_fallback on, the entry trades
        the OPPOSITE direction of the read.
        """
        if self.config.daily_peak_mode:
            return self._loose_fallback(snapshots, summary)
        level = self.performance_store.fallback_tightening_level if self.performance_store is not None else 0
        base_relative_volume = max(1.0, self.config.min_relative_volume / 2) if self.performance_store is not None else 1.0
        relaxed = dataclasses.replace(
            self.config,
            min_change_percent=-5.0,
            max_change_percent=100.0,
            min_relative_volume=base_relative_volume + 0.25 * level,
            min_average_volume=50_000,
            max_spread_percent=3.0 - 0.5 * level,
        )
        bulls = screen_candidates(snapshots, relaxed)
        # Bearish reads only count as "rejected by the gates" when the gates
        # were actually allowed to consider them (shorts enabled). With shorts
        # off, a loser was never a candidate — don't paradox-buy it.
        bears: list[RankedCandidate] = []
        if self.allow_shorts:
            relaxed_bear = dataclasses.replace(relaxed, min_change_percent=1.0)
            bears = screen_loser_candidates(snapshots, relaxed_bear)

        # Paradox mode fades the read, so the WEAKEST conviction is the juiciest
        # target (screens sort best-first, so take the tail). With-grain mode
        # wants the strongest survivor, as before.
        weakest = self.config.paradox_fallback
        if self.config.account_price_priority or self.config.full_account_allocation:
            if weakest and not self.config.account_price_priority:
                # The score-first strategy takes the tail of each ranked list on ties.
                bulls = bulls[::-1]
                bears = bears[::-1]
            candidates = [(candidate, "fallback") for candidate in bulls] + [
                (candidate, "fallback_loser") for candidate in bears
            ]
            if not candidates:
                return None
            if self.config.highest_score_priority or not self.config.account_price_priority:
                candidates.sort(key=lambda item: item[0].score, reverse=not weakest)
            elif weakest:
                candidates.sort(key=lambda item: (item[0].score, -item[0].snapshot.price))
            else:
                candidates.sort(key=lambda item: (-item[0].snapshot.price, -item[0].score))
            selected = None
            for candidate, profile in candidates:
                short = (profile == "fallback" if weakest else profile == "fallback_loser")
                if short and not self.allow_shorts:
                    continue
                if not self._spread_ok_at_entry(candidate.snapshot.symbol, summary):
                    continue
                if self._selection_budget is not None and self._entry_quote is not None:
                    if self._entry_quote.ask > self._selection_budget:
                        continue
                if weakest and not self._paradox_tape_ok(candidate.snapshot.symbol, "short" if short else "long", summary):
                    continue
                selected = candidate, profile
                break
            if selected is None:
                return None
            chosen, profile = selected
            read = "bullish" if profile == "fallback" else "bearish"
            reason = f"best-odds eligible {read} read (score {chosen.score})"
            if weakest:
                reason = f"weakest eligible {read} read (score {chosen.score}); inverse execution"
            elif self.config.account_price_priority and not self.config.highest_score_priority:
                reason = "highest-priced affordable fallback"
            summary.events.append(LoopEvent("fallback_entry_candidate", chosen.snapshot.symbol,
                                            reason))
            return ProfiledCandidate(chosen, profile), True
        best_bull = (bulls[-1] if weakest else bulls[0]) if bulls else None
        best_bear = (bears[-1] if weakest else bears[0]) if bears else None
        if best_bull is None and best_bear is None:
            return None
        if best_bull is None:
            chosen, profile = best_bear, "fallback_loser"
        elif best_bear is None:
            chosen, profile = best_bull, "fallback"
        elif weakest:
            chosen, profile = (
                (best_bull, "fallback") if best_bull.score <= best_bear.score else (best_bear, "fallback_loser")
            )
        else:
            chosen, profile = (
                (best_bull, "fallback") if best_bull.score >= best_bear.score else (best_bear, "fallback_loser")
            )
        read = "bullish" if profile == "fallback" else "bearish"
        flavor = "weakest" if weakest else "best-odds"
        summary.events.append(
            LoopEvent(
                "fallback_entry_candidate",
                chosen.snapshot.symbol,
                f"{flavor} fallback, {read} read (score {chosen.score})",
            )
        )
        return ProfiledCandidate(chosen, profile), True

    def _loose_fallback(
        self,
        snapshots: list[MarketSnapshot],
        summary: LoopSummary,
    ) -> tuple[ProfiledCandidate, bool] | None:
        """Archived peak strategy fallback. The timed strategy uses the separate session contest.

        The weakest bullish read and the weakest bearish read compete on one scale and the weaker of
        the two wins: a weak bullish read is shorted and a weak bearish read is bought. Eligibility is
        deliberately loose so a trade happens on as many days as possible: an affordable, tradable
        quote with some volume and a read in either direction. The base floors and buying-power
        ceiling are hard limits; a spread cap applies only if enabled. Learned tightening rungs and
        the tape only break exact ties in weakness; they never displace a weaker read.
        """
        level = self.performance_store.fallback_tightening_level if self.performance_store is not None else 0
        base_cap = self.config.fallback_max_spread_percent
        paradox = self.config.paradox_fallback
        pool: list[tuple[float, int, str, MarketSnapshot, str]] = []
        for snapshot in snapshots:
            score = fallback_read_score(snapshot, self.config)
            if score is None:
                continue
            tier = self._fallback_tier(snapshot, snapshot.spread_percent if snapshot.live_quote_available else None,
                                      level, base_cap)
            profile = "fallback" if snapshot.change_percent > 0 else "fallback_loser"
            pool.append((score, -tier, snapshot.symbol, snapshot, profile))
        pool.sort(key=lambda item: item[:3])
        roster = tuple((symbol, profile) for _, _, symbol, _, profile in pool)
        if roster != self._fallback_roster:
            # A changed ranking may have introduced a weaker read on an earlier page.
            self._fallback_quote_offset = 0
            self._fallback_roster = roster
        budget = self._selection_budget
        picks: list[tuple[int, int, int, float, MarketSnapshot, str]] = []
        start = self._fallback_quote_offset if self._fallback_quote_offset < len(pool) else 0
        for index, (score, _, symbol, snapshot, profile) in enumerate(pool[start:start + FALLBACK_EXAMINE_LIMIT]):
            if picks and score != picks[0][3]:
                break  # every later read is stronger than the executable weakest one
            if (self.config.timed_trailing_mode and isinstance(self.broker, WebullSandboxBroker)
                    and not self.broker.depth_available(reserve=self._scan_reserve())):
                summary.events.append(LoopEvent("depth_wait", symbol, "fallback quote budget reached"))
                if not picks:
                    self._fallback_quote_offset = start + index
                    return None
                break
            short = (profile == "fallback") if paradox else (profile == "fallback_loser")
            if short and (not self.allow_shorts or not self._short_entry_open()):
                continue
            if not self._spread_ok_at_entry(symbol, summary, max_spread=self._entry_spread_cap(True)):
                continue
            if budget is not None and self._entry_quote is not None and self._entry_quote.ask > budget:
                continue
            live_spread = None
            if self._entry_quote is not None:
                bid, ask = self._entry_quote.bid, self._entry_quote.ask
                live_spread = float((ask - bid) / ((ask + bid) / 2) * 100)
            tier = self._fallback_tier(snapshot, live_spread, level, base_cap)
            rank = self._fallback_tape_rank(symbol, "short" if short else "long")
            picks.append((-tier, rank, index, score, snapshot, profile))
        if not picks:
            self._fallback_quote_offset = start + FALLBACK_EXAMINE_LIMIT if start + FALLBACK_EXAMINE_LIMIT < len(pool) else 0
            return None
        self._fallback_quote_offset = 0
        negative_tier, _, _, score, chosen, profile = min(picks, key=lambda item: item[:3])
        read = "bullish" if profile == "fallback" else "bearish"
        short = (profile == "fallback") if paradox else (profile == "fallback_loser")
        summary.events.append(LoopEvent(
            "fallback_entry_candidate", chosen.symbol,
            f"absolute weakest eligible read: {read} (score {score}; quality rung {-negative_tier}/{level}); "
            f"{'inverse' if paradox else 'with-read'} execution ({'short' if short else 'buy'})",
        ))
        return ProfiledCandidate(RankedCandidate(chosen, score), profile), True

    @staticmethod
    def _fallback_tier(snapshot: MarketSnapshot, spread: float | None, level: int, base_cap: float) -> int:
        """Highest learned-tightening rung (0..level) this pick clears; an unknown spread clears none above 0."""
        tier = 0
        for rung in range(1, level + 1):
            if (snapshot.volume < FALLBACK_MIN_VOLUME + FALLBACK_VOLUME_STEP * rung
                    or snapshot.relative_volume < FALLBACK_RELATIVE_VOLUME_STEP * rung
                    or spread is None or spread > max(1.0, base_cap - 0.75 * rung)):
                break
            tier = rung
        return tier

    def _fallback_tape_rank(self, symbol: str, direction: str) -> int:
        """Tiebreak only: 0 = the tape agrees with the trade, 1 = flat or unknown, 2 = it runs against the trade."""
        trend = self._symbol_trend(symbol)
        if trend is None:
            return 1
        return 0 if trend == ("down" if direction == "short" else "up") else 2

    def _local_order(self, order_id: Any) -> Any | None:
        """Find a tracked order locally (PaperBroker.orders / Webull adapter._orders)."""
        orders = getattr(self.broker, "orders", None)
        if orders is None:
            orders = getattr(self.broker, "_orders", None)
        if isinstance(orders, dict):
            return orders.get(order_id)
        return None

    def _tracked_orders(self) -> list[Any]:
        """All locally tracked orders (PaperBroker.orders / Webull adapter._orders)."""
        orders = getattr(self.broker, "orders", None)
        if orders is None:
            orders = getattr(self.broker, "_orders", None)
        if isinstance(orders, dict):
            return list(orders.values())
        return []

    def _track_exit(self, symbol: str, order: Any, side: OrderSide, quantity: int, summary: LoopSummary,
                    *, attempt: int = 0) -> None:
        """Register an in-flight exit order: one per symbol, fill-verified."""
        self._stop_allocation(summary, "exit submitted")
        self._exit_order_ids.add(order.order_id)
        if self.performance_store is not None:
            self.performance_store.track_order(order, "EXIT")
        self._pending_exits[symbol] = {
            "order_id": order.order_id,
            "side": side,
            "quantity": quantity,
            "polls": 0,
            "attempt": attempt,
        }

    def _watchdog_pending_exits(self, summary: LoopSummary, positions: dict[str, Position]) -> None:
        """Verify exit orders actually fill; chase aggressively when they don't.

        A submitted exit is a promise, not a hope: if the position is gone the
        ghost order is canceled; if the order filled or died it's cleared; if
        it's still resting after exit_chase_polls polls, cancel it and resubmit
        it as a freshly priced marketable limit whose collar past the touch
        doubles with every attempt (longs and short covers alike).
        """
        for symbol, pending in list(self._pending_exits.items()):
            if self._now().timestamp() < self._exit_retry.get(symbol, (0, 0))[0]:
                continue
            position = positions.get(symbol)
            order = self._local_order(pending["order_id"])
            if order is None:
                raise RuntimeError(f"Cannot reconcile pending exit for {symbol}; no replacement submitted")
            if position is None or position.quantity == 0:
                if order is not None and order.status is OrderStatus.OPEN:
                    try:
                        if not self._cancel_confirmed(pending["order_id"], symbol, summary):
                            continue
                        summary.events.append(
                            LoopEvent("ghost_exit_canceled", symbol, "position already flat; canceled the stale exit order")
                        )
                    except Exception:
                        raise
                self._pending_exits.pop(symbol, None)
                self.exit_plans.pop(symbol, None)
                self._persist_plans()
                continue
            if order is not None and order.status is not OrderStatus.OPEN:
                self._pending_exits.pop(symbol, None)
                if position is not None and position.quantity != 0:
                    self._flattened.discard(symbol)
                continue  # FILLED is logged by _log_fills; CANCELED lets exit logic re-fire fresh
            session = self._exit_trading_session(symbol)
            if session == "CLOSED":
                if order is not None and order.status is OrderStatus.OPEN:
                    if not self._cancel_confirmed(pending["order_id"], symbol, summary):
                        self._defer_exit(symbol, "market closed; working exit cancellation not confirmed", summary)
                        continue
                self._pending_exits.pop(symbol, None)
                self._flattened.discard(symbol)
                summary.events.append(
                    LoopEvent("exit_deferred", symbol, "market closed; will retry at the next supported session")
                )
                continue
            if self._placement.blocked or self._exit_is_blocked(symbol, session):
                continue
            pending["polls"] += 1
            if pending["polls"] < self.config.exit_chase_polls:
                continue
            side = pending["side"]
            quantity = pending["quantity"]
            plan = self.exit_plans.get(symbol)
            latched = plan is not None and plan.liquidation_requested
            attempt = pending.get("attempt", 0) + 1
            forced = self._exit_is_forced(symbol, plan)
            if self.config.daily_peak_mode and not self.config.timed_trailing_mode:
                if not latched or session != "CORE":
                    quote = self.broker.get_latest_quote(symbol)
                    if quote is None:
                        continue
                    entry = self._entry_fills.get(symbol, position.average_price)
                    if not latched and not (quote.bid > entry if side is OrderSide.SELL else quote.ask < entry):
                        if self._cancel_confirmed(pending["order_id"], symbol, summary):
                            self._pending_exits.pop(symbol, None)
                        continue
            if isinstance(self.broker, WebullSandboxBroker) and not self.config.daily_peak_mode:
                quote = self.broker.get_latest_quote(symbol)
                depth = None if quote is None else (
                    quote.bid_volume if side is OrderSide.SELL else quote.ask_volume
                )
                if depth is None or not depth.is_finite() or depth <= 0:
                    if not pending.get("liquidity_wait_logged"):
                        summary.events.append(
                            LoopEvent("exit_liquidity_wait", symbol, "exit remains pending; executable quote depth unavailable; no replacement submitted")
                        )
                        pending["liquidity_wait_logged"] = True
                    continue
            try:
                chase_limit = None
                if self.config.daily_peak_mode:
                    # With no price for a replacement the working order stays: cancelling it first would leave nothing.
                    chase_limit = self._exit_terms(symbol, side, session, forced=forced, attempt=attempt)[1]
                if not self._cancel_confirmed(pending["order_id"], symbol, summary):
                    self._defer_exit(symbol, "working exit cancellation/fills not reconciled", summary)
                    continue
                self._log_fills(summary)
                current = self.broker.get_position(symbol)
                if current is None or (current.quantity if side is OrderSide.SELL else -current.quantity) <= 0:
                    continue
                quantity = min(quantity - order.filled_quantity, abs(current.quantity))
                if quantity <= 0:
                    continue
                chased, quantity = self._submit_exit_order(
                    symbol, side, quantity,
                    OrderType.LIMIT if self.config.daily_peak_mode else OrderType.MARKET, summary,
                    trading_session=session, limit_price=chase_limit, forced=forced, attempt=attempt,
                )
            except _ExitReconciliationPending as exc:
                self._defer_exit(symbol, str(exc), summary)
                continue
            except ValueError as exc:
                summary.events.append(LoopEvent("exit_quote_wait", symbol, str(exc)))
                continue
            except Exception as exc:
                if self._ongoing_cancel(exc):
                    self._defer_exit(symbol, "broker cancellation in progress", summary)
                    continue
                if self._is_deterministic_rejection(exc):
                    blocked_session = self._exit_trading_session(symbol)
                    self._block_exit(symbol, blocked_session)
                    if order.status is not OrderStatus.OPEN:
                        self._pending_exits.pop(symbol, None)
                        self._flattened.discard(symbol)
                    summary.events.append(
                        LoopEvent("exit_chase_blocked", symbol,
                                  f"chase rejected by platform; {self._exit_retry_note(blocked_session)}")
                    )
                    continue
                raise
            self._track_exit(symbol, chased, side, quantity, summary, attempt=attempt)
            self._exit_retry.pop(symbol, None)
            summary.exits.append(chased)
            summary.events.append(
                LoopEvent("exit_chase", symbol,
                          f"exit unfilled after {pending['polls']} polls; "
                          + (f"re-priced limit={chased.limit_price} (attempt {attempt})"
                             if self.config.daily_peak_mode else "chased aggressively"))
            )

    def _log_fills(self, summary: LoopSummary) -> None:
        """Log newly filled entries/exits with prices; exits include dollar P&L.

        Entry fills also re-anchor the exit bracket to the ACTUAL fill price —
        with patient-limit entries the fill can sit a few percent below the
        decision price, and the bracket should guard what we truly paid.
        """
        orders = self._tracked_orders()
        if self.performance_store is not None and self.config.timed_trailing_mode:
            # The same broker poll can report a late entry and an older bracket fill.
            # Account for every entry before computing the exit basis or stopping additions.
            orders.sort(key=lambda order: order.order_id not in self._entry_order_ids)
        for order in orders:
            if self.performance_store is not None:
                role = "ENTRY" if order.order_id in self._entry_order_ids else "EXIT" if order.order_id in self._exit_order_ids else None
                if role is not None:
                    prior = self.performance_store.data["fills"].get(self.performance_store.key(order), {}).get("quantity", 0)
                    received = self._now()
                    self.performance_store.record_fill(order, role, received)
                    if self.campaign_paths is not None:
                        checkpoint = self.performance_store.data["fills"].get(self.performance_store.key(order), {})
                        opened = self.performance_store.data["active"].get(order.symbol)
                        if opened and checkpoint.get("quantity", 0) > prior:
                            try:
                                self.campaign_paths.fill(opened, received, entering=role == "ENTRY")
                            except Exception as error:
                                logging.getLogger("god_help_tradebot").warning(
                                    "[recording_gap] fill path: %s", type(error).__name__)
                    filled = getattr(order, "filled_quantity", 0) or (order.quantity if order.status is OrderStatus.FILLED else 0)
                    if role == "ENTRY":
                        if filled > prior and order.fill_price is not None:
                            self._on_entry_filled(order, summary)
                            allocation = self.performance_store.data.get("allocation")
                            if allocation and allocation["symbol"] == order.symbol:
                                self._allocation_event(allocation, summary, "allocation_fill", f"priced {filled - prior} more shares")
                        # A cancellation can repeat the last partial fill. The ledger
                        # checkpoint, not a change in status, determines new shares.
                        continue
                    if order.order_id in self._protection_order_ids and filled > prior:
                        target = getattr(order, "leg", None) == TAKE_PROFIT_LEG
                        trigger = "take_profit_order" if target else "broker_stop_exit"
                        plan = self.exit_plans.get(order.symbol)
                        if plan:
                            self.exit_plans[order.symbol] = dataclasses.replace(
                                plan, liquidation_requested=True,
                                exit_trigger=(plan.exit_trigger or trigger) if target else trigger,
                                exit_requested_at=plan.exit_requested_at or self._now().isoformat())
                            self._persist_plans()
                        self.performance_store.note_exit_trigger(
                            order.symbol, trigger,
                            f"filled {filled - prior} at the broker-held {'take-profit' if target else 'stop'}")
                        self._stop_allocation(summary, f"broker {'take-profit' if target else 'stop'} filled")
                        summary.events.append(LoopEvent(
                            "broker_target_fill" if target else "broker_stop_fill", order.symbol,
                            f"filled {filled - prior}; broker {'take-profit' if target else 'stop'} executed"
                            + ("; remaining legs are cancelled and any rest sold at market" if order.status is OrderStatus.OPEN
                               or filled < order.quantity else "")))
            if (
                order.order_id in self._logged_fills
                or (order.status is not OrderStatus.FILLED and not (
                    self.performance_store is not None and order.status is OrderStatus.CANCELED
                    and getattr(order, "filled_quantity", 0) > 0
                ))
                or order.fill_price is None
            ):
                continue
            if order.order_id in self._entry_order_ids:
                self._on_entry_filled(order, summary)
            elif order.order_id in self._exit_order_ids:
                self._on_exit_filled(order, summary)
            else:
                continue  # not one of ours (e.g. externally submitted)
            self._logged_fills.add(order.order_id)

    def _fill_exit_plan(self, symbol: str, fill: Decimal, quantity: int, direction: str,
                        liquidation_requested: bool = False, *, overnight_hold: bool = False) -> ExitPlan:
        stop_pct, target_pct = exit_fractions(self.config, self._fallback_trade(symbol))
        direction_sign = Decimal("-1" if direction == "short" else "1")
        return ExitPlan(
            symbol, quantity,
            fill * (Decimal("1") + direction_sign * target_pct),
            fill * (Decimal("1") - direction_sign * stop_pct),
            direction, liquidation_requested,
            overnight_hold=overnight_hold and direction == "long",
        )

    def _on_entry_filled(self, order: Any, summary: LoopSummary) -> None:
        """Record the entry fill and re-anchor the bracket to the true price."""
        if (order.side is OrderSide.SHORT and isinstance(self.broker, WebullSandboxBroker)
                and hasattr(self.recorder, "record_short_fill")):
            try:
                self.recorder.record_short_fill(self._now(), order)
            except (OSError, TypeError, ValueError) as error:
                logging.getLogger("god_help_tradebot").warning("[recording_gap] short fill: %s", type(error).__name__)
        fill = order.fill_price
        trade = self.performance_store.data["active"].get(order.symbol) if self.performance_store else None
        if trade is not None:
            fill = Decimal(trade["entry_notional"]) / trade["entry_quantity"]
        self._entry_fills[order.symbol] = fill
        plan = self.exit_plans.get(order.symbol)
        if plan is None and self.performance_store is not None:
            direction = "short" if order.side is OrderSide.SHORT else "long"
            plan = self._fill_exit_plan(order.symbol, fill, getattr(order, "filled_quantity", 0) or order.quantity, direction,
                                        overnight_hold=trade is not None and trade.get("overnight_hold") is True)
        if plan is not None:
            stop_pct, target_pct = exit_fractions(self.config, self._fallback_trade(order.symbol))
            if plan.direction == "short":
                target = fill * (Decimal("1") - target_pct)
                stop = fill * (Decimal("1") + stop_pct)
            else:
                target = fill * (Decimal("1") + target_pct)
                stop = fill * (Decimal("1") - stop_pct)
            self.exit_plans[order.symbol] = ExitPlan(
                symbol=order.symbol,
                quantity=trade["entry_quantity"] - trade["exit_quantity"] if trade is not None else plan.quantity,
                target_price=target,
                stop_price=stop,
                direction=plan.direction,
                liquidation_requested=plan.liquidation_requested,
                exit_trigger=plan.exit_trigger,
                exit_requested_at=plan.exit_requested_at,
                opened_day=(trade or {}).get("submitted_session") or plan.opened_day or (
                    trading_period_day(self._now()).isoformat() if self.config.daily_peak_mode else None),
                overnight_hold=plan.overnight_hold or (plan.direction == "long" and trade is not None
                                                       and trade.get("overnight_hold") is True),
            )
            self._persist_plans()
        summary.events.append(
            LoopEvent("entry_filled", order.symbol, f"order total filled {getattr(order, 'filled_quantity', 0) or order.quantity} of {order.quantity} @ {order.fill_price}; aggregate entry average {fill}")
        )

    def _on_exit_filled(self, order: Any, summary: LoopSummary) -> None:
        """Log the exit fill with the trade's realized dollar P&L."""
        fill = order.fill_price
        quantity = getattr(order, "filled_quantity", 0) or order.quantity
        pending = self._pending_exits.get(order.symbol)
        if pending is not None and pending["order_id"] == order.order_id:
            del self._pending_exits[order.symbol]
        self._filled_exits_pending_reconcile.add(order.symbol)
        verb = "covered" if order.side is OrderSide.BUY else "sold"
        entry_price = self._entry_fills.get(order.symbol)
        if entry_price is None:
            detail = f"{verb} {quantity} @ {fill} (entry price unknown)"
        else:
            if order.side is OrderSide.SELL:
                pnl = (fill - entry_price) * quantity
            else:  # buy-to-cover a short
                pnl = (entry_price - fill) * quantity
            sign = "+" if pnl >= 0 else "-"
            outcome = "win" if pnl > 0 else ("loss" if pnl < 0 else "flat")
            detail = f"{verb} {quantity} @ {fill} (entry {entry_price}) P&L {sign}${abs(pnl):,.2f} [{outcome}]"
        summary.events.append(LoopEvent("exit_filled", order.symbol, detail))

    def _cancel_confirmed(self, order_id: int, symbol: str, summary: LoopSummary) -> bool:
        if self._account_disputed or self.performance_store and self.performance_store.data.get("submission_uncertain"):
            return False
        order = self._local_order(order_id)
        if isinstance(self.broker, WebullSandboxBroker):
            if order is None or not order.client_order_id:
                raise RuntimeError(f"Cannot verify cancellation for {symbol}: missing tracked client order ID")
            record = self._account_read(lambda: self.broker.get_order_status(order.client_order_id))
            status = str((record or {}).get("status", "")).upper()
            if not status:
                summary.events.append(LoopEvent("cancel_pending", symbol, "broker order status unavailable; reconciliation required"))
                return False
            # An acknowledged request can later return to working status.
            # Retry only a confirmed working order, never a pending cancel.
            clock = self._now().timestamp()
            resend = (self.config.timed_trailing_mode and status in {"SUBMITTED", "PARTIAL_FILLED"}
                      and clock - self._cancel_sent_at.get(order_id, 0.0) >= CANCEL_RESEND_SECONDS)
            if status not in WEBULL_STATUS_MAP and (order_id not in self._cancel_requested or resend):
                pending = status in {"PENDING_CANCEL", "PENDING_CANCELED", "CANCEL_PENDING", "CANCELLING", "CANCELING"}
                if not pending:
                    try:
                        self.broker.cancel_order(order_id)
                    except Exception as exc:
                        if "ongoing cancellation" not in str(exc).lower():
                            raise
                    finally:
                        order.status = OrderStatus.OPEN
                        if self.config.timed_trailing_mode:
                            self._cancel_sent_at[order_id] = clock
                            self._cancel_requested.add(order_id)
                self._cancel_requested.add(order_id)
                if self.performance_store:
                    tracked = self.performance_store.data["orders"].get(self.performance_store.key(order))
                    if tracked is not None:
                        tracked["cancel_requested"] = True
                        self.performance_store.save()
                if not pending:
                    record = self._account_read(lambda: self.broker.get_order_status(order.client_order_id))
            status = str((record or {}).get("status", "")).upper()
            if record:
                self.broker.apply_order_status(order, record)
            if status == "FILLED":
                self._cancel_requested.discard(order_id)
                summary.events.append(LoopEvent("cancel_raced_fill", symbol, "order filled during cancellation; replacement blocked"))
                return False
            if WEBULL_STATUS_MAP.get(status) is not OrderStatus.CANCELED:
                order.status = OrderStatus.OPEN
                summary.events.append(
                    LoopEvent("cancel_pending", symbol, "server cancellation not confirmed; replacement blocked")
                )
                return False
            order.status = OrderStatus.CANCELED
            self._cancel_requested.discard(order_id)
        else:
            canceled = self.broker.cancel_order(order_id)
            if canceled is None or canceled.status is not OrderStatus.CANCELED:
                return False
        return True

    def _reconcile_pending_entry(self, summary: LoopSummary) -> None:
        """Reconcile an entry without duplicating an unfilled order."""
        pending = self._pending_limit
        if pending is None:
            return
        order = self._local_order(pending["order_id"])
        if order is None:
            raise RuntimeError("Pending entry order cannot be reconciled; refusing to resubmit")
        confirmed_reprice = (order.status is OrderStatus.CANCELED and "reprice" in pending
                             and order.broker_status in {"CANCELED", "CANCELLED"})
        if order.status is not OrderStatus.OPEN and not confirmed_reprice:
            self._pending_limit = None
            self._cancel_requested.discard(order.order_id)
            if order.status is OrderStatus.CANCELED:
                self._finish_canceled_entry(order, summary)
            return  # FILLED: position management takes over
        symbol = pending["symbol"]
        paused = self.performance_store is not None and self.performance_store.data["paused"]
        plan = self.exit_plans.get(symbol)
        stopped = (self.config.full_account_allocation and
                   self.performance_store.data["active"].get(symbol, {}).get("allocation_stop_reason"))
        if (not self.allow_entries or paused or stopped or (plan and plan.liquidation_requested)
                or not self._entry_order_open(symbol, order.side)):
            if not confirmed_reprice and not self._cancel_confirmed(pending["order_id"], symbol, summary):
                return
            self._log_fills(summary)
            self._pending_limit = None
            self._finish_canceled_entry(order, summary)
            if order.status is OrderStatus.CANCELED:
                reason = stopped or "new entries disabled, paused or outside the entry window"
                summary.events.append(LoopEvent("entry_canceled", symbol, f"{reason}; partial position remains managed"))
            return
        if (self.config.native_stop_orders and order.filled_quantity and symbol not in self._protected_symbols
                and not (self.config.timed_trailing_mode and order.order_type is OrderType.MARKET
                         and symbol not in self._protection_gaps)):
            # A market remainder executes within moments; cancelling it would only end the allocation early.
            if confirmed_reprice or self._cancel_confirmed(pending["order_id"], symbol, summary):
                self._log_fills(summary)
                self._pending_limit = None
                self._finish_canceled_entry(order, summary)
                summary.events.append(LoopEvent("entry_protection_wait", symbol,
                                                "entry remainder canceled until native stop coverage is confirmed"))
            return
        if self.config.daily_peak_mode and order.order_type is OrderType.LIMIT:
            pending["polls"] += 1
            if pending["polls"] >= max(1, self.config.entry_chase_polls):
                try:
                    self._chase_limit_entry(pending, order, summary)
                except ValueError as exc:
                    summary.events.append(LoopEvent("entry_quote_wait", symbol, str(exc)))
                except Exception as exc:
                    if self._pending_limit is not None or not self._is_deterministic_rejection(exc):
                        raise
                    self._entry_blocked.add(symbol)
                    summary.events.append(LoopEvent("entry_blocked", symbol, f"replacement rejected ({_error_summary(exc)})"))
                if self._pending_limit is None:
                    self._finish_canceled_entry(order, summary)
            return
        if not pending.get("wait_logged"):
            summary.events.append(LoopEvent("entry_wait", symbol, "market entry pending; no duplicate submitted"))
            pending["wait_logged"] = True

    def _finish_canceled_entry(self, order: PaperOrder, summary: LoopSummary) -> None:
        """A confirmed cancellation without a replacement ends the chunk, not a filled position."""
        self._cancel_requested.discard(order.order_id)
        if order.broker_status in {"REJECTED", "FAILED"}:
            self._entry_blocked.add(order.symbol)
            summary.events.append(LoopEvent("entry_blocked", order.symbol,
                                            f"broker reported {order.broker_status}; skipped for today"))
        self._pending_entry = None
        allocation = self.performance_store.data.get("allocation") if self.performance_store else None
        if allocation and allocation["key"] == self.performance_store.key(order):
            self._stop_allocation(summary, "entry canceled without replacement")
        if not order.filled_quantity:
            position = self.broker.get_position(order.symbol)
            if not (position and position.quantity) and not (
                self.performance_store and order.symbol in self.performance_store.data["active"]
            ):
                self.exit_plans.pop(order.symbol, None)

    def _chase_limit_entry(self, pending: dict, order: PaperOrder, summary: LoopSummary) -> None:
        anchor = pending.get("anchor") or order.limit_price
        record = self.performance_store.data["orders"].get(self.performance_store.key(order), {}) if self.performance_store else {}
        fallback, overnight_hold = pending.get("reprice", (record.get("fallback") is True,
                                                           record.get("overnight_hold") is True))
        prior_filled = order.filled_quantity
        if order.status is OrderStatus.OPEN:
            if order.order_id not in self._cancel_requested:
                # A limit that still crosses the book gains nothing by losing queue priority.
                if not self._spread_ok_at_entry(order.symbol, summary, max_spread=self._entry_spread_cap(fallback)):
                    return
                book = self._entry_quote
                if book is None or order.limit_price is None:
                    raise _EntryPricingUnavailable("working limit and executable book required before repricing")
                if (book.ask <= order.limit_price if order.side is OrderSide.BUY else book.bid >= order.limit_price):
                    pending["polls"] = 0
                    return
            if not self._cancel_confirmed(order.order_id, order.symbol, summary):
                if order.order_id in self._cancel_requested:
                    # The next sync may remove the terminal order from the ledger before the chase resumes.
                    pending["reprice"] = (fallback, overnight_hold)
                return
        elif order.status is not OrderStatus.CANCELED or "reprice" not in pending:
            return
        self._cancel_requested.discard(order.order_id)
        self._log_fills(summary)
        self._pending_limit = None
        self._pending_entry = None
        if order.broker_status in {"REJECTED", "FAILED", "EXPIRED"}:
            return  # terminal, but not an acknowledged cancellation to replace
        if self.performance_store and self.performance_store.data["paused"]:
            return
        if self.config.native_stop_orders and order.filled_quantity > prior_filled:
            summary.events.append(LoopEvent("entry_protection_wait", order.symbol,
                                            "fill raced cancellation; protect the new quantity before adding exposure"))
            return
        quantity = order.quantity - getattr(order, "filled_quantity", 0)
        session = self._exit_trading_session(order.symbol)
        price = None  # Full allocation reprices and resizes against a new book inside submission.
        if not self.config.full_account_allocation:
            from .risk import allocation_quantity
            _, price = self._execution_terms(order.symbol, order.side, session, force_limit=True)
            buying_power = self._account_value()
            if price is None or buying_power is None or buying_power <= 0:
                raise _EntryPricingUnavailable("current limit price and buying power required for replacement")
            power = Decimal(str(buying_power))
            quantity = min(quantity, allocation_quantity(power, Decimal(str(price)), power, OrderType.LIMIT))
        if quantity <= 0:
            raise _EntryPricingUnavailable("no affordable unfilled shares for replacement")
        replacement = self._submit_execution_order(order.symbol, order.side, quantity, OrderType.LIMIT, summary,
                                                   trading_session=session,
                                                   entry=True, fallback=fallback, limit_price=price)
        self._entry_order_ids.add(replacement.order_id)
        if self.performance_store:
            self.performance_store.track_order(replacement, "ENTRY", fallback=fallback, chase_anchor=anchor,
                                               entry_profile=record.get("entry_profile"), overnight_hold=overnight_hold)
            allocation = self.performance_store.data.get("allocation")
            if allocation is not None and allocation["symbol"] == order.symbol:
                allocation["key"] = self.performance_store.key(replacement)
                allocation["quantity"] = replacement.quantity
                self.performance_store.save()
        self._pending_entry = order.symbol
        self._pending_limit = {"order_id": replacement.order_id, "symbol": order.symbol, "side": order.side,
                               "quantity": replacement.quantity, "polls": 0, "anchor": anchor}
        summary.entries.append(replacement)
        summary.events.append(LoopEvent("entry_chase", order.symbol, f"confirmed cancellation; replaced remaining {replacement.quantity} shares"))

    def _direction_still_valid(self, profiled: ProfiledCandidate, summary: LoopSummary) -> bool:
        """Veto a main read only when the entire book has crossed an observed direction anchor."""
        quote = self._entry_quote
        if not self.config.timed_trailing_mode or quote is None:
            return True
        snapshot = profiled.candidate.snapshot
        short = self._profile_side(profiled.profile) == "bearish"
        anchors = [snapshot.open_price]
        # A fade can still be above yesterday's close while heading down from the open.
        if profiled.profile != "fade":
            anchors.append(snapshot.previous_close)
        for value in anchors:
            if value is None or not 0 < value < float("inf"):
                continue
            anchor = Decimal(str(value))
            if (quote.bid > anchor if short else quote.ask < anchor):
                summary.events.append(LoopEvent("direction_reversed", snapshot.symbol,
                                                f"fresh book contradicts {profiled.profile} at {anchor}"))
                return False
        return True

    def _observe_alternate_trends(self, symbol: str, *, allocation: bool = False) -> None:
        """Start optional market-data checks alongside the real main trend recheck."""
        if (self._decision_books is None or not self.config.require_trend_alignment
                or not isinstance(self.broker, WebullSandboxBroker)):
            return
        try:
            from .ranking_books import nominees
            from .ranking_trends import TrendObserver
            shadow = getattr(self.recorder, "shadow", None)
            if not getattr(shadow, "config", None):
                return
            if allocation:
                names = self.recorder.allocation_nominees(self._now(), symbol)
            else:
                names = nominees(dict(entry={"symbol": symbol}, contenders=list(self._contenders.values())))
            if names:
                if not hasattr(self, "_trend_observer"):
                    self._trend_observer = TrendObserver(shadow.config)
                self._alternative_trends = self._trend_observer.observe(names)
        except Exception as error:
            logging.getLogger("god_help_tradebot").warning("[research_capture_gap] trend: %s", type(error).__name__)

    def _enter(
        self,
        chosen: tuple[ProfiledCandidate, bool],
        summary: LoopSummary,
    ) -> None:
        profiled, is_fallback = chosen
        # Timed picks carry the actual execution side. Legacy profiles may still invert it.
        paradox = is_fallback and self.config.paradox_fallback
        symbol = profiled.candidate.snapshot.symbol
        if not is_fallback:
            self._observe_alternate_trends(symbol)
        go_short = (
            profiled.profile in ("fade", "loser")
            or (is_fallback and profiled.profile.endswith("_short"))
            or (paradox and profiled.profile == "fallback")
            or (is_fallback and not paradox and profiled.profile == "fallback_loser")
        )
        if go_short:
            if not self.allow_shorts:
                if paradox and profiled.profile == "fallback":
                    summary.events.append(
                        LoopEvent(
                            "fallback_paradox_blocked",
                            symbol,
                            "low-conviction bullish read would be shorted, but shorts are off; stood down",
                        )
                    )
                return  # shorting not enabled
            if not self._short_entry_open():
                return  # outside the entry window
            if paradox and profiled.profile == "fallback":
                # The regular-session fallback only prefers an agreeing tape (see _loose_fallback); never a veto.
                if not self.config.daily_peak_mode and not self._paradox_tape_ok(symbol, "short", summary):
                    return
                summary.events.append(
                    LoopEvent("paradox_fallback", symbol, "low-conviction bullish read; shorting it instead")
                )
            self._enter_short(profiled, summary)
            return
        if paradox and profiled.profile == "fallback_loser":
            if not self.config.daily_peak_mode and not self._paradox_tape_ok(symbol, "long", summary):
                return
            summary.events.append(
                LoopEvent("paradox_fallback", symbol, "low-conviction bearish read; buying it instead")
            )
        snapshot = profiled.candidate.snapshot
        if self.config.daily_peak_mode and not self._market_open():
            return
        if not is_fallback and not self._entry_gates_pass(snapshot.symbol, "long", summary):
            return
        if not self._spread_ok_at_entry(snapshot.symbol, summary, max_spread=self._entry_spread_cap(is_fallback),
                                        stage="validate"):
            return
        if is_fallback and not self._fallback_direction_valid(snapshot.symbol, self._entry_quote, summary):
            return
        if not is_fallback and not self._direction_still_valid(profiled, summary):
            return
        session = self._exit_trading_session(snapshot.symbol)
        # Fixed-percentage bracket: works at the open before a day's range exists.
        entry = Decimal(str(snapshot.price))
        if self.config.account_price_priority or self.config.full_account_allocation:
            entry = self._entry_quote.ask if self._entry_quote is not None else Decimal(str(snapshot.ask))
        stop_pct, target_pct = exit_fractions(self.config, is_fallback)
        stop_price = entry * (Decimal("1") - stop_pct)
        account_value = self._account_value()
        try:
            plan = build_trade_plan(
            float(entry), float(stop_price), self.config, account_value=account_value,
            order_type=OrderType.LIMIT if self.config.full_account_allocation else OrderType.MARKET,
            )
        except ValueError:
            if self.config.account_price_priority or self.config.full_account_allocation:
                summary.events.append(LoopEvent("sizing_blocked", snapshot.symbol, "refreshed buying power cannot support this entry"))
            return
        try:
            order_type, limit_price = self._entry_terms(snapshot.symbol, OrderSide.BUY)
            if limit_price is not None and not self.config.full_account_allocation:
                account_value = self._account_value()
                plan = build_trade_plan(limit_price, limit_price * (1 - self.config.stop_pct),
                                        self.config, account_value=account_value, order_type=OrderType.LIMIT)
            order = self._submit_execution_order(
                snapshot.symbol, OrderSide.BUY, plan.quantity, order_type, summary,
                trading_session=session,
                entry=True, fallback=is_fallback,
                entry_profile=profiled.profile, campaign_value=account_value,
                main_pick=None if is_fallback else profiled,
                limit_price=limit_price,
            )
        except ValueError as exc:
            if not self.config.daily_peak_mode:
                raise
            summary.events.append(LoopEvent("entry_quote_wait", snapshot.symbol, str(exc)))
            return
        except Exception as exc:
            if self._is_deterministic_rejection(exc):
                # Platform rejected the entry (buying-power headroom, quantity
                # cap, eligibility). Block this candidate for today and move on.
                self._entry_blocked.add(snapshot.symbol)
                summary.events.append(
                    LoopEvent("entry_blocked", snapshot.symbol, f"entry rejected by platform ({_error_summary(exc)}); skipped for today")
                )
                return
            raise
        summary.entries.append(order)
        self._pending_entry = snapshot.symbol
        self._entry_order_ids.add(order.order_id)
        if self.performance_store is not None:
            self.performance_store.track_order(order, "ENTRY", fallback=is_fallback, entry_profile=profiled.profile)
            self._begin_allocation(order, is_fallback, account_value, summary)
        self._pending_limit = {
            "order_id": order.order_id, "symbol": snapshot.symbol,
            "side": OrderSide.BUY, "quantity": order.quantity, "polls": 0,
        }
        summary.events.append(
            LoopEvent(
                "entry",
                snapshot.symbol,
                f"submitted buy {order.quantity} [{profiled.profile}] (score {profiled.candidate.score}); "
                f"session={session}; type={order.order_type.value}; limit={order.limit_price}",
            )
        )
        self.exit_plans[snapshot.symbol] = ExitPlan(
            symbol=snapshot.symbol,
            quantity=order.quantity,
            target_price=entry * (Decimal("1") + target_pct),
            stop_price=plan.stop_price,
            opened_day=trading_period_day(self._now()).isoformat() if self.config.daily_peak_mode else None,
        )
        if is_fallback:
            summary.events.append(self._fallback_entry_event(snapshot.symbol))

    def _fallback_entry_event(self, symbol: str) -> LoopEvent:
        detail = ("fallback: CORE market entry, +4% target and 2% stop per priced fill, closing-minute liquidation"
                  if self.config.timed_trailing_mode else
                  "loose fallback: broker-held 10% stop, no target; exits in the closing minute" if self.config.daily_peak_mode
                  else "entered on relaxed best-odds gates")
        return LoopEvent("fallback_entry", symbol, detail)

    def _enter_short(self, profiled: ProfiledCandidate, summary: LoopSummary) -> None:
        """Enter a short on a fade/loser candidate: stop above, target below."""
        if not self._short_entry_open():
            return
        snapshot = profiled.candidate.snapshot
        is_fallback = profiled.profile == "fallback" or profiled.profile.startswith("fallback_")
        if not is_fallback and not self._entry_gates_pass(snapshot.symbol, "short", summary):
            return
        if not self._spread_ok_at_entry(snapshot.symbol, summary, max_spread=self._entry_spread_cap(is_fallback),
                                        stage="validate"):
            return
        if is_fallback and not self._fallback_direction_valid(snapshot.symbol, self._entry_quote, summary):
            return
        if not is_fallback and not self._direction_still_valid(profiled, summary):
            return
        # Short bracket with the stop above entry and the target below.
        entry = Decimal(str(snapshot.price))
        if self.config.account_price_priority or self.config.full_account_allocation:
            entry = self._entry_quote.bid if self._entry_quote is not None else Decimal(str(snapshot.bid))
        stop_pct, target_pct = exit_fractions(self.config, is_fallback)
        stop_price = entry * (Decimal("1") + stop_pct)
        account_value = self._account_value()
        try:
            plan = build_short_plan(
            float(entry), float(stop_price), self.config, account_value=account_value,
            order_type=OrderType.LIMIT if self.config.full_account_allocation else OrderType.MARKET,
            )
        except ValueError:
            if self.config.account_price_priority or self.config.full_account_allocation:
                summary.events.append(LoopEvent("sizing_blocked", snapshot.symbol, "refreshed buying power cannot support this short entry"))
            return
        session = self._exit_trading_session()
        try:
            order_type, limit_price = self._entry_terms(snapshot.symbol, OrderSide.SHORT)
            order = self._submit_execution_order(
                snapshot.symbol, OrderSide.SHORT, plan.quantity, order_type, summary,
                trading_session=session, entry=True, limit_price=limit_price,
                entry_profile=profiled.profile, campaign_value=account_value,
                fallback=is_fallback, main_pick=None if is_fallback else profiled,
            )
        except ValueError as exc:
            if not self.config.daily_peak_mode and not isinstance(exc, _EntryPricingUnavailable):
                raise
            summary.events.append(LoopEvent("entry_quote_wait", snapshot.symbol, str(exc)))
            return
        except Exception as exc:
            if self._is_deterministic_rejection(exc):
                self._entry_blocked.add(snapshot.symbol)
                summary.events.append(
                    LoopEvent("entry_blocked", snapshot.symbol, f"short entry rejected: {_error_summary(exc)}")
                )
                return
            raise
        summary.entries.append(order)
        self._pending_entry = snapshot.symbol
        self._entry_order_ids.add(order.order_id)
        if self.performance_store is not None:
            self.performance_store.track_order(order, "ENTRY", fallback=is_fallback, entry_profile=profiled.profile)
            self._begin_allocation(order, is_fallback, account_value, summary)
        self._pending_limit = {
            "order_id": order.order_id, "symbol": snapshot.symbol,
            "side": OrderSide.SHORT, "quantity": order.quantity, "polls": 0,
        }
        summary.events.append(
            LoopEvent(
                "entry",
                snapshot.symbol,
                f"submitted short {order.quantity} [{profiled.profile}] (score {profiled.candidate.score}); "
                f"session={session}; type={order.order_type.value}; limit={order.limit_price}",
            )
        )
        self.exit_plans[snapshot.symbol] = ExitPlan(
            symbol=snapshot.symbol,
            quantity=order.quantity,
            target_price=entry * (Decimal("1") - target_pct),
            stop_price=plan.stop_price,
            direction="short",
            opened_day=trading_period_day(self._now()).isoformat() if self.config.daily_peak_mode else None,
        )
        if is_fallback:
            summary.events.append(self._fallback_entry_event(snapshot.symbol))

    def _entry_spread_cap(self, fallback: bool) -> float | None:
        """The configured cap when enabled (None = main); uncapped mode still ranks spread quality.

        In daily mode learned tightening only ranks fallback picks (see `_loose_fallback`), so the
        base cap, when enabled, stays the hard limit through submission and limit chases.
        """
        if not fallback:
            return None
        if self.config.daily_peak_mode:
            return self.config.fallback_max_spread_percent
        level = self.performance_store.fallback_tightening_level if self.performance_store is not None else 0
        return max(1.0, self.config.fallback_max_spread_percent - 0.75 * level)

    def _stage_quote(self, symbol: str, stage: str, cohort_quote: Quote | None) -> tuple[Quote | None, datetime]:
        quote = cohort_quote
        if quote is None:
            quote = (self.broker.get_execution_quote(symbol) if isinstance(self.broker, WebullSandboxBroker)
                     else self.broker.get_latest_quote(symbol))
        when = self._now()
        if self._decision_books is not None:
            from .recorder import SessionRecorder
            try:
                book = SessionRecorder._quote_to_dict(quote) if quote else None
            except (ValueError, ArithmeticError, TypeError, AttributeError):
                book = {}  # mark a recording gap without changing the trade decision
            self._decision_stages.append({"stage": stage, "symbol": symbol, "time": when.isoformat(), "book": book})
        return quote, when

    def _spread_ok_at_entry(self, symbol: str, summary: LoopSummary, max_spread: float | None = None,
                            *, cohort_quote: Quote | None = None, stage: str = "rank") -> bool:
        """Screener prices can rank a symbol but cannot authorize an entry."""
        self._entry_quote = None
        webull = isinstance(self.broker, WebullSandboxBroker)
        quote, checked_at = self._stage_quote(symbol, stage, cohort_quote)
        if self._decision_books is not None:
            if quote is None:
                self._decision_books.pop(symbol, None)
                if webull and self.broker.depth_available():
                    self._decision_checks[symbol] = "no_book"
            elif quote is not None and self._decision_checks.get(symbol) == "no_book":
                del self._decision_checks[symbol]
        if quote is None and not (webull or self.config.full_account_allocation):
            return True  # legacy paper strategies may price a simulated order from their snapshot
        if (quote is None or quote.symbol != symbol or
                not all(v.is_finite() and v > 0 for v in (quote.last, quote.bid, quote.ask)) or quote.bid > quote.ask):
            summary.events.append(LoopEvent("quote_rejected", symbol, "no valid two-sided quote; no entry submitted"))
            return False
        if self.config.daily_peak_mode and quote.asof is not None:
            now = checked_at.astimezone(EASTERN)
            session = get_trading_session(now.date())
            if self.config.timed_trailing_mode and (
                    quote.asof.tzinfo is None or not 0 <= (now - quote.asof).total_seconds() <= 30):
                summary.events.append(LoopEvent("quote_rejected", symbol, "execution quote stale or future-dated"))
                return False
            if session and session.market_open <= now < session.market_close and quote.asof < session.market_open:
                if self._decision_books is not None:
                    self._decision_books.pop(symbol, None)
                    self._decision_checks[symbol] = "no_book"
                summary.events.append(LoopEvent("quote_rejected", symbol, "waiting for a regular-session execution quote"))
                return False
        if cohort_quote is None or self._decision_books is not None:
            self._record_quotes([quote])
        if (stage in ("allocation", "submit") and quote.asof is not None
                and self._stop_at_protection(quote, summary)):
            return False
        if self.config.timed_trailing_mode and not all(
                self.config.accepts_price(float(value)) for value in (quote.bid, quote.ask, quote.last)):
            summary.events.append(LoopEvent("entry_price_rejected", symbol, "live bid, ask or last outside entry price band"))
            return False
        spread_pct = (quote.ask - quote.bid) * 200 / (quote.bid + quote.ask)
        if not self.config.accepts_spread(spread_pct, max_spread):
            summary.events.append(
                LoopEvent("spread_rejected", symbol, f"live spread {spread_pct:.2f}% too wide at entry")
            )
            return False
        if (webull or quote.ask_volume is not None or quote.bid_volume is not None) and not all(
                v is not None and v.is_finite() and v > 0 and (not self.config.timed_trailing_mode or v >= 1)
                for v in (quote.bid_volume, quote.ask_volume)):
            summary.events.append(LoopEvent("quote_rejected", symbol, "positive two-sided depth unavailable; no entry submitted"))
            return False
        self._entry_quote = quote
        return True

    def _symbol_trend(self, symbol: str) -> str | None:
        from .patterns import trend_direction

        trend = None
        if isinstance(self.broker, WebullSandboxBroker) and self.broker.session is not None:
            trend = trend_direction(self.broker, symbol)
        if self._decision_books is not None:
            key = f"{symbol}:recheck" if symbol in self._decision_checks else symbol
            self._decision_checks[key] = trend or "unknown"
        return trend

    def _entry_gates_pass(self, symbol: str, direction: str, summary: LoopSummary) -> bool:
        """Accuracy gates for confirmed entries: tape alignment with the direction."""
        if not self.config.require_trend_alignment:
            return True
        # Consume a primed observation only once. Submission must still recheck the trend.
        trend = self._cohort_trends.pop(symbol) if symbol in self._cohort_trends else self._symbol_trend(symbol)
        if trend is None:
            return True  # no bar data — don't block on missing information
        aligned = (direction == "long" and trend == "up") or (direction == "short" and trend == "down")
        if not aligned:
            summary.events.append(
                LoopEvent("trend_misaligned", symbol, f"{direction} entry skipped: tape is {trend}")
            )
        return aligned

    def _first_confirmed(
        self,
        ranked: list[RankedCandidate],
        summary: LoopSummary,
    ) -> RankedCandidate | None:
        """Return the top-ranked candidate that also passes confirmation, if enabled."""
        for candidate in ranked:
            symbol = candidate.snapshot.symbol
            if self._passes_confirmation(symbol, summary):
                return candidate
        return None

    def _passes_confirmation(
        self,
        symbol: str,
        summary: LoopSummary,
        direction: str = "bullish",
        fast: bool = False,
        tape: bool = False,
    ) -> bool:
        if self.confirmation is None:
            return True
        self._confirm_budget_used += 1
        self._tape_check = tape
        try:
            report = self._confirm(symbol, direction)
        finally:
            self._tape_check = False
        score = getattr(report, "score", None)
        passed = getattr(report, "passed", None)
        if passed is None and score is not None:
            passed = score >= self.min_confirmation_score
        elif passed and score is not None and score < self.min_confirmation_score:
            passed = False
        if self.config.timed_trailing_mode and (
                type(score) not in (int, float) or not 0.5 < score <= 1
                or type(getattr(report, "signals_present", None)) is not int):
            # Neither a neutral blend nor a missing component count establishes direction.
            passed = False
        if passed is None:
            return True
        # Quorum: enough signal groups must have real data behind the score.
        signals_present = getattr(report, "signals_present", None)
        if passed and signals_present is not None and signals_present < self.config.min_signals_present:
            passed = False
            summary.events.append(
                LoopEvent("insufficient_signals", symbol, f"only {signals_present} signal group(s) with data")
            )
        # Double confirmation: two consecutive passes before entry. Pre-pop
        # candidates are early by definition — one pass is enough when enabled.
        key = (symbol, direction)
        require_double = self.config.require_double_confirmation and not (
            fast and self.config.prepop_fast_trigger
        )
        if passed and require_double:
            self._confirmed_this_poll.add(key)
            if key not in self._confirmed_last_poll:
                summary.events.append(
                    LoopEvent("confirmation_pending", symbol, f"{direction} pass 1/2; needs a second consecutive pass")
                )
                passed = False
        elif not passed:
            self._confirmed_last_poll.discard(key)
            self._confirmed_this_poll.discard(key)
        summary.events.append(
            LoopEvent(
                "confirmation",
                symbol,
                f"{direction} score {score if score is not None else 'n/a'} -> {'pass' if passed else 'reject'}",
            )
        )
        return bool(passed)

    def _confirm(self, symbol: str, direction: str = "bullish") -> Any:
        """Run confirmation, supplying the shared market backdrop when available.

        Main-strategy entry checks (`_tape_check`) also supply the broad-index trend.
        """
        cached = getattr(self, "_research_confirmations", {}).get((symbol, direction, self._tape_check))
        if cached is not None:
            return cached
        if (self.confirmation in (confirm_candidate, None)) and isinstance(self.broker, WebullSandboxBroker):
            confirm = confirm_candidate if direction == "bullish" else confirm_candidate_bearish
            report = confirm(
                self.broker,
                symbol,
                min_score=self.min_confirmation_score,
                market_news=self._market_news_report(),
                include_orderflow=self.config.daily_peak_mode,
                market_tape=self._market_tape() if self._tape_check else None,
                signal_profile=self.config.confirmation_profile,
            )
        else:
            report = self.confirmation(symbol)
        if self.recorder is not None:
            try:
                self.recorder.record_confirmation(self._now(), symbol, direction, report)
            except (OSError, TypeError, ValueError) as error:
                logging.getLogger("god_help_tradebot").warning(
                    "[recording_gap] confirmation %s: %s", symbol, type(error).__name__)
        return report

    @classmethod
    def _research_cohort(cls, work: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """Reserve a comparison for each available side and fill the remaining slots in rank order."""
        if not work:
            return []
        symbol, profile = work[0]
        chosen = {symbol: profile}
        for other, candidate in work[1:]:
            if other != symbol and cls._profile_side(candidate) != cls._profile_side(profile):
                chosen[other] = candidate
                break
        for other, candidate in work:
            chosen.setdefault(other, candidate)
            if len(chosen) == 3:
                break
        return list(chosen.items())

    def _record_primed_rank(self, symbol: str, quote: Quote, received: datetime) -> None:
        """Save an alternative's actual rank observation without creating a new market tick."""
        from .execution_evidence import observed_quote
        from .recorder import SessionRecorder

        try:
            book = SessionRecorder._quote_to_dict(quote)
            if quote.symbol == symbol and observed_quote(book, received):
                self._primed_stages.append((received, dict(stage="rank", symbol=symbol,
                                                          time=received.isoformat(), book=book)))
        except (ValueError, ArithmeticError, TypeError, AttributeError):
            return  # Optional alternative. Absence remains a gap in any replay requiring it.

    def _prime_research_confirmations(self, work: list[tuple[str, str]]) -> None:
        """Observe a bounded cohort before selection; the live check reuses this poll's same report."""
        prior = self._tape_check
        quotes = []
        self._cohort_quotes = {}
        try:
            self._tape_check = True
            for symbol, profile in work:
                if (isinstance(self.broker, WebullSandboxBroker)
                        and not self.broker.depth_available(reserve=self._scan_reserve())):
                    break
                direction = self._profile_side(profile)
                key = (symbol, direction, True)
                if key not in self._research_confirmations:
                    self._research_confirmations[key] = self._confirm(symbol, direction)
                if symbol in self._cohort_quotes:
                    continue
                quote = self.broker.get_execution_quote(symbol)
                if quote is not None:
                    if self._decision_books is not None:
                        self._record_primed_rank(symbol, quote, self._now())
                    quotes.append(quote)
                    self._cohort_quotes[symbol] = quote
                    if self.config.require_trend_alignment:
                        self._cohort_trends[symbol] = self._symbol_trend(symbol)
        except Exception as error:
            logging.getLogger("god_help_tradebot").warning(
                "[research_capture_gap] confirmation cohort: %s; ordinary entry checks continue", type(error).__name__)
        finally:
            self._tape_check = prior
            self._record_quotes(quotes)

    def _market_news_report(self) -> Any | None:
        """Fetch the broad market backdrop and refresh it every 30 minutes."""
        clock = time.monotonic()
        if self._market_news is None or self._market_news_at is None or clock - self._market_news_at >= 1800:
            self._market_news_at = clock
            try:
                from .worldnews import fetch_market_news

                self._market_news = fetch_market_news()
            except Exception:
                self._market_news = None
        return self._market_news

    def _market_tape(self) -> str | None:
        """Broad-index tape: "up"/"down" when SPY and QQQ 5m trends agree, else None (cached 5 min)."""
        clock = time.monotonic()
        if self._market_tape_at is not None and clock - self._market_tape_at < 300:
            return self._market_tape_value
        from .patterns import trend_direction

        trends = {trend_direction(self.broker, symbol) for symbol in ("SPY", "QQQ")}
        self._market_tape_value = trends.pop() if len(trends) == 1 else None
        self._market_tape_at = clock
        return self._market_tape_value

    def _account_value(self) -> float | None:
        """Buying power for account-percentage sizing, when the broker supports it."""
        getter = getattr(self.broker, "get_buying_power", None)
        if not callable(getter):
            return None
        try:
            value = getter()
        except Exception as error:
            import logging
            logging.getLogger("god_help_tradebot").warning(
                "[account_buying_power_wait] %s; new allocation blocked", type(error).__name__,
            )
            return None
        if value is None:
            return None
        return float(value)

    def _core_session_open(self) -> bool:
        now = self._now()
        session = get_trading_session(now.date())
        return session is not None and session.market_open <= now < session.market_close

    def _short_entry_open(self) -> bool:
        if self.config.daily_peak_mode:
            return self._market_open()
        now = self._now().astimezone(EASTERN)
        session = get_trading_session(now.date())
        return session is not None and session.market_open <= now < session.market_close

    def _market_open(self, *, reduced: bool = False) -> bool:
        """Entry permission, never used to gate protection or liquidation."""
        if self.config.daily_peak_mode:
            now = self._now().astimezone(EASTERN)
            allowed = entry_window_open(now, reduced=reduced) if self.config.timed_trailing_mode else order_window_open(now)
            return allowed and not self._overdue_symbols(now.date())
        now = self._now()
        session = get_trading_session(now.date())
        return session is not None and session.market_open <= now < session.exit_time

    def _scan_open(self) -> bool:
        """Scanning (and pre-open arming) starts a few minutes before the open; orders wait for it."""
        if self.config.daily_peak_mode:
            now = self._now().astimezone(EASTERN)
            window = opening_scan if self.config.timed_trailing_mode and not self.config.allow_fallback else scan_window_open
            return window(now, self.config.scan_lead_minutes) and not self._overdue_symbols(now.date())
        return self._market_open()

    def _in_entry_cooldown(self) -> bool:
        """True during the first entry_cooldown_minutes after the open."""
        if self.config.daily_peak_mode:
            return False
        if self.config.entry_cooldown_minutes <= 0:
            return False
        now = self._now()
        session = get_trading_session(now.date())
        if session is None:
            return False
        from datetime import timedelta

        return session.market_open <= now < session.market_open + timedelta(
            minutes=self.config.entry_cooldown_minutes
        )


def _default_now() -> "datetime":
    from datetime import datetime

    from .schedule import EASTERN

    return datetime.now(EASTERN)


def _error_summary(exc: Exception) -> str:
    """Compact one-line description of a platform rejection for log events."""
    text = str(exc)
    for marker in ("Code: ", "Msg: "):
        if marker in text:
            text = text.split(marker, 1)[1]
    return text.split(", RequestID")[0].strip()[:120]


def build_exit_plan(plan: TradePlan, symbol: str) -> ExitPlan:
    """Convert a risk TradePlan into the loop's ExitPlan."""
    return ExitPlan(
        symbol=symbol,
        quantity=plan.quantity,
        target_price=plan.target_price,
        stop_price=plan.stop_price,
    )


def run_sandbox_monitor(
    *,
    poll_seconds: float = 5.0,
    max_polls: int | None = None,
    allow_entries: bool = False,
    snapshot_provider: Callable[[], list[MarketSnapshot]] | None = None,
    confirmation: Callable[[str], Any] | None = None,
    use_events: bool = False,
) -> LoopSummary:
    """Connect the sandbox adapter and start the loop.

    With allow_entries enabled and no snapshot_provider, the loop auto-discovers
    candidates from both the top-gainers (momentum) and most-active (pre-pop)
    lists, picks the higher-odds candidate, and falls back to best-odds entry if
    nothing passes the normal gates.
    """
    broker = WebullSandboxBroker.from_env().connect()
    loop = MonitorLoop(
        broker,
        allow_entries=allow_entries,
        snapshot_provider=snapshot_provider,
        confirmation=confirmation,
        poll_seconds=poll_seconds,
        max_polls=max_polls,
        use_events=use_events,
    )
    return loop.run()


__all__ = [
    "ExitPlan",
    "LoopEvent",
    "LoopSummary",
    "MonitorLoop",
    "build_exit_plan",
    "run_sandbox_monitor",
]
