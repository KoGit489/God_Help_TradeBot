"""Run the bot end-to-end: connect, start the loop, and shut down cleanly.

`run_bot` wires the sandbox adapter to the monitoring loop with all research
layers on by default, persists exit plans to disk, and logs to a rotating file.
The daily strategy also keeps four review logs beside it (win rate, peak study,
Top Gainer/Loser list, Top 3 list); the research worker adds `strategy_lab.log`.
Ctrl+C stops the loop gracefully. Live mode remains locked off.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from datetime import datetime, timedelta
from decimal import Decimal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable

from .broker import WebullSandboxBroker, is_service_unavailable_error
from .config import BotConfig
from .execution_guard import exclusive_runner
from .confirm import confirm_candidate
from .monitor import ENTRY_ATTEMPTS_PER_CYCLE, FALLBACK_MIN_VOLUME, LoopEvent, LoopSummary, MonitorLoop
from .recorder import SessionRecorder, list_recorded_days
from .state import StateStore, EquityPerformanceStore
from .study import load_study_state, run_study, save_study_state, write_config_file
from .schedule import EASTERN, ENTRY_WINDOW_DESCRIPTION, get_trading_session, opening_entry, execution_priority
from .topmovers import MoverListArchive

LOG_FILE = Path("bot.log")

# One rotating file per review logger, written beside the main log. The research worker's own
# `strategy_lab.log` lives in the same directory but is written only by the worker process.
REVIEW_LOGS = {
    "win": "win_rate.log",
    "peak": "peak_study.log",
    "top_mover": "top_mover.log",
    "top3": "top3_mover.log",
    "fallback": "fallback.log",
}
WIN_RATE_EVENTS = frozenset({"trade_completed", "fallback_trade_completed", "loss_refinement",
                             "trade_performance_review", "fallback_performance_review"})
# The peak study's live watch, its exit orders, and the grading of every exit against the best price of the day.
PEAK_EVENTS = frozenset({
    "peak_watch", "peak_bar_extremes", "peak_review_wait", "peak_window_missed", "peak_news", "peak_news_wait",
    "peak_context_wait",
    "main_peak_result", "fallback_peak_result", "main_peak_review", "fallback_peak_review",
    "main_peak_investigation", "fallback_peak_investigation",
})
FAST_POLL_SECONDS = 5.0
# News refreshes in the background while a position is held; the log shows a first status after a minute, then every
# quarter hour, and a failing source at once.
NEWS_FIRST_STATUS_SECONDS = 60.0
NEWS_STATUS_SECONDS = 900.0

def review_channel(kind: str, detail: str = "") -> str | None:
    """The review log an event belongs to, or None when it belongs to the main log only."""
    if kind in WIN_RATE_EVENTS or kind == "historical_trade_carried":
        return "win"
    if kind in PEAK_EVENTS or (kind == "exit_triggered" and detail.startswith("peak_exit_order")):
        return "peak"
    if kind.startswith("top3_mover_"):
        return "top3"
    if kind.startswith("top_mover_"):
        return "top_mover"
    return None


def _review_loggers(log_file: str | Path, *, include_peak: bool = True) -> dict[str, logging.Logger]:
    loggers = {}
    for channel, filename in REVIEW_LOGS.items():
        if channel == "peak" and not include_peak:
            continue
        review_logger = logging.getLogger(f"god_help_tradebot.review.{channel}")
        review_logger.setLevel(logging.INFO)
        review_logger.propagate = False
        for handler in list(review_logger.handlers):
            handler.close()
            review_logger.removeHandler(handler)
        handler = RotatingFileHandler(Path(log_file).parent / filename, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        review_logger.addHandler(handler)
        loggers[channel] = review_logger
    return loggers


def _poll_interval(loop, config: BotConfig, poll_seconds: float) -> float:
    """Seconds to wait between polls.

    The daily strategy polls every few seconds while it holds a position or has an order working, and around the
    moments that matter when flat: the open (entry) and the closing minute (flatten and reviews). The closing window is
    read from the day's own session, so early closes are covered.
    """
    if not config.daily_peak_mode:
        return poll_seconds
    fast = min(poll_seconds, FAST_POLL_SECONDS)
    if getattr(loop, "protection_urgent", False):
        return loop.protection_poll(fast)
    now = loop._now().astimezone(EASTERN)
    if config.timed_trailing_mode:
        store = getattr(loop, "performance_store", None)
        campaign = store.data.get("allocation") if store is not None else None
        reduced = bool(campaign and campaign.get("entry_reduced") is True)
        if campaign or opening_entry(now, reduced=reduced):
            if loop.exit_plans and not loop._pending_limit and store is not None and not campaign:
                return fast
            next_minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
            return min(2.5, fast, (next_minute - now).total_seconds())
    if loop.exit_plans or loop._pending_limit or loop._pending_exits:
        if config.timed_trailing_mode:
            session = get_trading_session(now.date())
            if session and now < session.exit_time:
                return min(fast, (session.exit_time - now).total_seconds())
            if session and now < session.market_close:
                return min(fast, 2.5, (session.market_close - now).total_seconds())
        return fast
    session = get_trading_session(now.date())
    if session is not None and now < session.market_open:
        scan_start = session.market_open - timedelta(minutes=config.scan_lead_minutes)
        if now < scan_start:
            return min(poll_seconds, (scan_start - now).total_seconds())
        to_open = (session.market_open - now).total_seconds()
        if config.timed_trailing_mode and to_open <= 60:
            # Avoid exhausting the rolling market-data quota just before the bell.
            return min(poll_seconds, 25.0, to_open)
        return min(fast if to_open <= 60 else poll_seconds, to_open)
    if session is not None and (
        session.market_open <= now < session.market_open + timedelta(minutes=3)
        or session.exit_time - timedelta(minutes=3) <= now < session.market_close + timedelta(minutes=1)
    ):
        return fast
    recorder = getattr(loop, "recorder", None)
    if (config.timed_trailing_mode and config.research_enabled and session is not None
            and session.market_open <= now <= session.market_close
            and getattr(recorder, "_watch_day", None) == now.date() and getattr(recorder, "watched", None)):
        return min(poll_seconds, 10.0)
    return poll_seconds


def _closing_reserve(now: datetime) -> bool:
    """Reserve the last three pre-liquidation minutes and closing minute for account I/O."""
    local = now.astimezone(EASTERN)
    session = get_trading_session(local.date())
    return bool(session and session.exit_time - timedelta(minutes=3) <= local < session.market_close)


def _setup_logging(log_file: str | Path = LOG_FILE) -> logging.Logger:
    logger = logging.getLogger("god_help_tradebot")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        handler = RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        logger.addHandler(handler)
        console = logging.StreamHandler()
        console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        logger.addHandler(console)
    return logger


def _log_events(logger: logging.Logger, summary: LoopSummary, seen: int,
                review_loggers: dict[str, logging.Logger] | None = None) -> int:
    """Log new events since the last cycle; returns the new count."""
    for event in summary.events[seen:]:
        log = logger.warning if event.kind in {"service_unavailable_backoff", "exit_delayed", "bracket_degraded",
                                               "bracket_target_lost", "rate_limit_backoff"} else logger.info
        if event.kind in {"protection_gap", "placement_unverified", "order_submission_uncertain",
                          "position_disputed", "broker_discrepancy", "closing_deadline_risk"}:
            log = logger.critical
        log("[%s] %s: %s", event.kind, event.symbol, event.detail)
        if review_loggers:
            if event.kind.startswith("fallback_") and "fallback" in review_loggers:
                review_loggers["fallback"].info("[%s] %s: %s", event.kind, event.symbol, event.detail)
            channel = review_channel(event.kind, event.detail)
            if channel in review_loggers:
                review_loggers[channel].info("[%s] %s: %s", event.kind, event.symbol, event.detail)
    return len(summary.events)


def _log_rolling_reviews(loggers, previous, current):
    """Append only the channel whose settled results or delayed labels changed."""
    for metric, channel in (("win_rate", "win"), ("list", "top_mover"), ("top3", "top3"), ("fallback", "fallback")):
        group = current["metrics"][metric]
        if (channel not in loggers or group == (previous or {}).get("metrics", {}).get(metric)
                or not (group["samples"] or group["missing"])):
            continue
        recent = group["recent"]
        loggers[channel].info(
            "[rolling_review] %s through=%s hits=%s/%s missing=%s recent=%s/%s status=%s trend=%s diagnostic_only",
            metric, current["through_session"], group["hits"], group["samples"], group["missing"],
            recent["hits"], recent["samples"], group["status"], group["trend"])


def _log_review_line(logger: logging.Logger, review_loggers: dict[str, logging.Logger] | None, level: int,
                     kind: str, symbol: str, detail: str) -> None:
    """One event-shaped line for the main log and, when the event has one, its review log."""
    logger.log(level, "[%s] %s: %s", kind, symbol, detail)
    channel = review_channel(kind, detail)
    if review_loggers and channel in review_loggers:
        review_loggers[channel].log(level, "[%s] %s: %s", kind, symbol, detail)


def _start_peak_news(logger: logging.Logger, config: BotConfig):
    """The news service behind the peak read, or None.

    News is evidence, never a dependency: weight 0 switches it off, and a missing module or a constructor that fails
    leaves the bot trading on price, volume, momentum and order flow.
    """
    if config.peak_news_weight <= 0:
        logger.info("[peak_news_ready] disabled (peak_news_weight=0); the peak read uses price, volume, momentum and order flow only")
        return None
    try:
        from .peak import NEWS_ADVERSE_POINTS, NEWS_SUPPORT_POINTS
        from .peaknews import PeakNewsService
        service = PeakNewsService()
    except Exception as error:
        logger.warning("[peak_news_wait] %s: news unavailable; the peak read uses price, volume, momentum and order flow only",
                       type(error).__name__)
        return None
    logger.info("[peak_news_ready] Yahoo Finance headlines for the held stock plus Google News on the Fed and rates, inflation and jobs, "
                "world events, market movers and the stock's sector; weight=%.2f; refreshed in the background, never blocks an order; "
                "news adds up to %.0f points toward an exit when it threatens the position and takes up to %.0f off when it supports the run, "
                "only after price, volume or order flow already show strain, and never exits alone",
                config.peak_news_weight, NEWS_ADVERSE_POINTS, NEWS_SUPPORT_POINTS)
    return service


class _NewsStatusLog:
    """Reports the news cache while a position is held: once after a minute, then every quarter hour, and at once
    whenever the set of failing sources changes. A status call that fails is reported and never reaches the poll loop."""

    def __init__(self, service, emit: Callable[[int, str, str, str], None],
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._service = service
        self._emit = emit
        self._clock = clock
        self._since: float | None = None
        self._reported: float | None = None
        self._failing: frozenset[str] = frozenset()

    def tick(self, held) -> None:
        if not held:
            self._since = self._reported = None
            return
        now = self._clock()
        if self._since is None:
            self._since = now
        symbol = ",".join(sorted(held))
        wait, origin = ((NEWS_FIRST_STATUS_SECONDS, self._since) if self._reported is None
                        else (NEWS_STATUS_SECONDS, self._reported))
        due = now - origin >= wait
        try:
            status = self._service.status()
            failing = {str(key): str(error) for key, error in (status.get("failing") or {}).items()}
            if not due and frozenset(failing) == self._failing:
                return
            self._failing, self._reported = frozenset(failing), now
            headlines = status.get("headlines") or {}
            counts = " ".join(f"{scope}={headlines.get(scope, 0)}" for scope in ("symbol", "macro", "sector"))
            ages = [age for age in (status.get("refresh_age_s") or {}).values() if isinstance(age, (int, float))]
            refresh = f"stalest refresh {max(ages):.0f}s ago" if ages else "no refresh has completed yet"
            if failing:
                shown = ", ".join(f"{key} ({error.split(':', 1)[0]})" for key, error in sorted(failing.items())[:4])
                more = f" and {len(failing) - 4} more" if len(failing) > 4 else ""
                self._emit(logging.WARNING, "peak_news_wait", symbol,
                           f"{len(failing)} news {'source' if len(failing) == 1 else 'sources'} failing: {shown}{more}; their headlines "
                           f"are ignored, the peak read continues on the other evidence and each source is retried after a back-off; "
                           f"cached headlines {counts}; {refresh}")
            else:
                self._emit(logging.INFO, "peak_news", symbol, f"cached headlines {counts}; {refresh}; all sources healthy")
        except Exception as error:
            if due:
                self._reported = now
                self._emit(logging.WARNING, "peak_news_wait", symbol,
                           f"{type(error).__name__}: news status unavailable; the peak read continues on the other evidence")


class _StartupStopped(Exception):
    pass


def _retry_account_read(operation: Callable, logger: logging.Logger, stop_flag: Callable[[], bool] | None):
    attempts = 0
    while True:
        try:
            result = operation()
            if attempts:
                logger.info("[account_verification_recovered] startup account check succeeded")
            return result
        except Exception as error:
            if not is_service_unavailable_error(error):
                raise
            if stop_flag and stop_flag():
                raise _StartupStopped()
            attempts += 1
            delay = min(300.0, 30.0 * 2 ** min(attempts - 1, 4))
            logger.warning("[service_unavailable_backoff] startup account verification unavailable; "
                           "retrying after %.0fs; trading remains blocked", delay)
            time.sleep(delay)
            if stop_flag and stop_flag():
                raise _StartupStopped()


@exclusive_runner()
def run_bot(
    *,
    config: BotConfig | None = None,
    poll_seconds: float = 30.0,
    max_polls: int | None = None,
    allow_entries: bool = True,
    use_events: bool = False,
    min_confirmation_score: float = 0.5,
    state_file: str | Path = "bot_state.json",
    log_file: str | Path = LOG_FILE,
    stop_flag: Callable[[], bool] | None = None,
    record_data: bool = True,
    data_dir: str | Path = "data",
    study_state_file: str | Path = "study_state.json",
    config_file: str | Path = "bot_config.json",
) -> LoopSummary:
    """Connect to the sandbox and run the monitoring loop until stopped.

    Exit plans persist to `state_file` so a restart resumes managing any open
    position. Errors inside a poll cycle are logged and the loop continues.
    """
    logger = _setup_logging(log_file)
    config = config or BotConfig()
    logger.info("bot starting: poll=%ss entries=%s", poll_seconds, allow_entries)

    broker = WebullSandboxBroker.from_env().connect()
    if not broker.sandbox_mode or broker.live_mode:
        raise RuntimeError("run_bot is sandbox-only; live mode is not enabled")
    performance_store = None
    try:
        if config.allow_shorts:
            _retry_account_read(broker.assert_margin_account, logger, stop_flag)
        if config.trade_review_enabled and isinstance(broker, WebullSandboxBroker):
            account_id = _retry_account_read(broker._resolve_account_id, logger, stop_flag)
            performance_store = EquityPerformanceStore("equity_performance.json", account_id)
            logger.info("[trade_review_ready] sandbox: completed=%s reviewed=%s target=4/5 paused=%s",
                    len(performance_store.data["trades"]), performance_store.data["reviewed_count"], performance_store.data["paused"])

        def verify_startup_account():
            if performance_store is not None:
                broker.assert_no_remote_open_orders(allowed_client_order_ids=performance_store.recovery_ids)
            else:
                broker.assert_no_remote_open_orders()
            broker.get_positions()

        _retry_account_read(verify_startup_account, logger, stop_flag)
        list_accounts = getattr(broker, "list_accounts", None)
        if callable(list_accounts):
            selected = next((item for item in _retry_account_read(list_accounts, logger, stop_flag) if item["selected"]), None)
            if selected is not None:
                logger.info("[account_ready] sandbox: account_id=%s account_number=%s type=%s required_suffix=%s",
                            selected["account_id"], selected["account_number"], selected["account_type"],
                            broker.config.account_suffix or "not set")
    except _StartupStopped:
        logger.info("stopping during startup account verification")
        return LoopSummary()
    if config.daily_peak_mode and performance_store is None:
        raise RuntimeError("regular-session mode requires the persistent execution and review ledger")
    review_loggers = {}
    if config.daily_peak_mode:
        review_loggers = _review_loggers(log_file, include_peak=not config.timed_trailing_mode)
        from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
        logger.warning(
            "[regular_session_mode] sandbox only; the pre-open scan starts %s minutes before the open; CORE %s entries %s "
            "(holidays and early closes come from the exchange calendar); %s; %s; execution time and fill prices are not guaranteed",
            config.scan_lead_minutes, "MARKET" if config.timed_trailing_mode else "LIMIT",
            ENTRY_WINDOW_DESCRIPTION if config.timed_trailing_mode else
            "run from the open until the closing minute",
            f"main = highest ranked confirmed LONG or SHORT with 30% range evidence (prior-session median range >= {REACH_MIN_PRIOR_RANGE:g}% "
            f"and premarket range >= {REACH_MIN_PREMARKET_RANGE:g}%), full available buying power; fallback = "
            "two-sided reversal, continuation or breakout with mandatory participation from 11:00 ET"
            if config.timed_trailing_mode else
            "main = strongest read, bullish buys / bearish shorts, full available buying power; fallback = loosest "
            f"weakest read traded inverse {config.fallback_after_minutes} minutes after the open when main found nothing",
            "MAIN holds a broker CORE GTC +30% take-profit and 10% stop-loss on every filled chunk; FALLBACK holds +4% "
            "and 2% protection; anything still open exits at MARKET in the closing minute (15:59 ET); no peak exit, "
            "no overnight carry; market execution is CORE-only"
            if config.timed_trailing_mode else
            "BOTH tiers have a broker-held CORE 10% stop and no profit target; peak or closing-minute LIMIT exit")
        logger.info("[review_logs] %s in %s; the research worker writes strategy_lab.log there",
                    ", ".join(REVIEW_LOGS[channel] for channel in review_loggers), Path(log_file).resolve().parent)
        from .selection_signals import REACH_RULES, SELECTION_RULES
        logger.info("[selection_signal_policy] rules=%s matched-time M5 volume and SPY/QQQ-relative strength; "
                    "bounded ranking only; missing data is reported; no exit authority", SELECTION_RULES)
        if config.timed_trailing_mode:
            logger.info("[reach_gate_policy] rules=%s; main needs prior-session median range >= %g%% and premarket "
                        "range >= %g%% from completed M5 bars; missing evidence never passes; two-sided main tier; "
                        "the fallback is not gated", REACH_RULES, REACH_MIN_PRIOR_RANGE, REACH_MIN_PREMARKET_RANGE)
            from .risk import MAX_SHARE_REDUCTIONS, OPENING_CHUNK_LIMIT
            logger.info("[entry_chunk_policy] initial_cap=%s; definite share-limit reductions=%s; "
                        "displayed_share_cap=disabled (both tiers); "
                        "fresh funding, book and deadline on each attempt", OPENING_CHUNK_LIMIT, MAX_SHARE_REDUCTIONS)
            logger.info("[entry_universe] $%g-$%g inclusive; spread cap=%s; "
                        "rank affordable picks; main favors volume-backed upside continuation",
                        config.min_symbol_price, config.max_symbol_price,
                        f"main={config.max_spread_percent:g}% fallback={config.fallback_max_spread_percent:g}%"
                        if config.spread_cap_enabled else "disabled (both tiers); ranking is not an execution-cost guarantee")

    loop = MonitorLoop(
        broker,
        config,
        confirmation=confirm_candidate,
        min_confirmation_score=min_confirmation_score,
        allow_entries=allow_entries,
        use_events=use_events,
        state_store=StateStore(state_file),
        performance_store=performance_store,
        recorder=SessionRecorder(data_dir) if record_data else None,
        poll_seconds=poll_seconds,
        max_polls=max_polls,
        mover_archive=MoverListArchive(Path(data_dir) / "top_movers") if config.daily_peak_mode else None,
    )
    news_status = None
    peak_context = None
    if config.daily_peak_mode:
        daily = performance_store.data["daily_reviews"]
        logger.info("[fallback_policy] enabled=%s inverse=%s starts=%sm after the open; %s; "
                    "competition volume>=%s spread cap=%s (persistent cost weighting %s/4, mandatory needs positive volume); shorts_enabled=%s main_checks_per_poll=%s; "
                    "scan_until=eligible_pick_or_cutoff; market_only=%s; pages_per_poll=%s; stop_chunks=distinct",
                    loop.config.allow_fallback, loop.config.paradox_fallback, loop.config.fallback_after_minutes,
                    "4% target and 2% stop; closing-minute market exit" if config.timed_trailing_mode else
                    "broker-held 10% stop, no target; peak exit or closing-minute LIMIT exit",
                    FALLBACK_MIN_VOLUME,
                    f"{loop.config.fallback_max_spread_percent:g}%" if loop.config.spread_cap_enabled else "disabled",
                    performance_store.fallback_tightening_level,
                    loop.allow_shorts, loop.config.max_confirmations_per_cycle, config.timed_trailing_mode, ENTRY_ATTEMPTS_PER_CYCLE)
        movers = performance_store.ensure_top_movers(loop._now())
        win_carried = set(daily["carried_trade_ids"])
        mover_carried = set(movers.get("carried_trade_ids", []))
        logger.info("[daily_reviews_ready] strategy=%s epoch=%s new_completed=%s historical_carried=%s",
                    daily["strategy"],
                    daily["started_at"], len(performance_store.data["trades"]) - daily["trade_offset"],
                    len(win_carried | mover_carried))
        if config.timed_trailing_mode:
            from .exits import BRACKET_RULES
            logger.info("[bracket_exit_ready] %s; main: CORE GTC +30%% take-profit limit and 10%% stop-loss per filled "
                        "chunk, priced from that chunk's fill and never repriced; the first leg to execute cancels the "
                        "others and flattens the rest at market; a refused pair degrades to a plain GTC stop-loss plus "
                        "the software take-profit; fallback: CORE GTC +4%% target and 2%% stop; contingency MARKET exit in the "
                        "closing minute (15:59 ET, earlier on half days); broker legs survive a bot outage; "
                        "a close missed by an outage exits at market at the next open",
                        BRACKET_RULES)
        else:
            peak = {tier: performance_store.peak_params(tier, loop.config) for tier in ("main", "fallback")}
            logger.info("[peak_study_ready] sensitivity main=%+d fallback=%+d; reviews main=%d fallback=%d; target=4/5 (persistent); "
                        "exit_score=%.1f min_run=%.1f%% confirm_polls=%d news_weight=%.2f; exits are LIMIT orders; "
                        "the closing minute and the 10%% stop are the backstops",
                        peak["main"].sensitivity, peak["fallback"].sensitivity,
                        len(daily["main"]), len(daily["fallback"]), loop.config.peak_exit_score,
                        loop.config.peak_min_run_percent, loop.config.peak_confirm_polls, loop.config.peak_news_weight)
            loop.peak_news = _start_peak_news(logger, loop.config)
            from .peakstudies import STUDY_RULES
            if isinstance(broker, WebullSandboxBroker) and broker.session is not None:
                from .peakcontext import PeakContextService, bls_calendar
                peak_context = loop.peak_context = PeakContextService(broker.session.data_client, logger,
                                                                      calendar=bls_calendar, review_logger=review_loggers["peak"])
            logger.info("[peak_context_ready] %s; eight evidence families including EMA 9/21; "
                        "bounded grouped evidence, no independent votes; missing sources abstain; "
                        "sector-ETF breadth proxy; options use sampled gamma/OI, not dealer inventory", STUDY_RULES)
        if loop.peak_news is not None:
            news_status = _NewsStatusLog(
                loop.peak_news,
                lambda level, kind, symbol, detail: _log_review_line(logger, review_loggers, level, kind, symbol, detail))
        logger.info("[top_mover_ready] list_level=%s/4 top3_level=%s/4 graded=%s pending=%s research_floor=%s target=4/5 (persistent); "
                    "ranks among returned Webull rows whose move started at $1-$20 (board price / (1 + change)); "
                    "the pick also counts when entered at $1-$20, wherever it finished; "
                    "win-rate reviews count actual outcomes, including market slippage",
                    performance_store.top_mover_level("list"), performance_store.top_mover_level("top3"),
                    sum(result["status"] == "graded" for result in movers["results"].values()),
                    len(performance_store.top_mover_pending()), movers["research_floor"])

    stop_requested = {"flag": False}
    research_worker = None
    execution_controller = None
    webull_history = None
    shadow = None
    shadow_worker = None
    if config.research_enabled:
        from .research import ExecutionController, ResearchWorker
        if performance_store is None:
            raise ValueError("research promotion requires the account-bound performance ledger")
        root = Path(state_file).resolve().parent / "research"
        research_worker = ResearchWorker(root, Path(data_dir).resolve(), log_dir=Path(log_file).resolve().parent)
        execution_controller = ExecutionController(root)
        execution_controller.restore(loop)
        from .webull_history import WebullHistoryResearch
        if isinstance(broker, WebullSandboxBroker):
            webull_history = WebullHistoryResearch(root / "webull", broker.session.data_client.market_data.get_batch_history_bar,
                                                  broker.session.data_client)
            if (config.timed_trailing_mode and loop.recorder is not None
                    and getattr(getattr(broker, "config", None), "sandbox_mode", False)):
                from .adaptive_capture import ShadowCapture
                from .shadow_worker import ShadowWorker
                shadow = loop.recorder.shadow = ShadowCapture(data_dir, broker.config)
                shadow_worker = ShadowWorker(root, Path(data_dir).resolve())
                logger.info("[shadow_ready] isolated sandbox quote and tick stream, no order access")

    if config.timed_trailing_mode:
        from .selection_policy import SELECTION_POLICY_RULES
        logger.info("[joint_research_ready] rules=%s; selection=%s confirmation=%s; "
                    "27 signal/execution combinations; all four logger targets=4/5; positive fallback net expectancy; "
                    "observed inputs, holdout, stress and prospective shadow required; review history retained",
                    SELECTION_POLICY_RULES, loop.config.selection_profile, loop.config.confirmation_profile)
        logger.info("[ranking_research_ready] main=%s fallback=%s | A-I paper rankings, one tier at a time, "
                    "recorded execution and independent forward comparison required",
                    "ABCDEFGHI"[loop.config.main_ranking], "ABCDEFGHI"[loop.config.fallback_ranking])

    if config.account_price_priority or config.full_account_allocation:
        buying_power = loop._account_value()
        if buying_power is not None and Decimal(str(buying_power)).is_finite() and buying_power >= 0:
            logger.info("[account_buying_power] sandbox: startup buying power $%.2f (whole-share sizing; no profit reserve)", buying_power)
        else:
            logger.warning("[account_buying_power] sandbox: startup buying power unavailable; entry scans blocked until it recovers")

    def _handle_signal(signum, frame):  # noqa: ARG001
        stop_requested["flag"] = True
        logger.info("shutdown requested (signal %s)", signum)

    previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            previous_handlers[sig] = signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass  # Not in the main thread (e.g. tests)

    pulse = None
    if (os.environ.get("TRADEBOT_SUPERVISED") == "1" and config.timed_trailing_mode
            and performance_store is not None and execution_controller is not None):
        from .paper_health import PaperPulse
        loop._maintenance_enabled = True
        loop._maintenance_block_promotion = True
        try:
            pulse = PaperPulse(root.parent / "maintenance")
        except Exception as error:
            logger.warning("[maintenance_gap] observer startup failed (%s)", type(error).__name__)
    summary = LoopSummary()
    seen_events = 0
    last_feedback = None
    halted_on_errors = False
    try:
        if use_events:
            loop.start_event_stream()
        while max_polls is None or summary.polls < max_polls:
            if stop_requested["flag"] or (stop_flag and stop_flag()):
                logger.info("stopping after %s polls", summary.polls)
                break
            poll_start = time.monotonic()
            if pulse is not None:
                loop._maintenance_block_promotion = not pulse.ready(loop._now())
            defer_background = getattr(loop, "protection_urgent", False)
            if config.timed_trailing_mode:
                defer_background = defer_background or execution_priority(loop._now()) or _closing_reserve(loop._now())
            if execution_controller is not None and not loop._account_recovery_required and not defer_background:
                try:
                    execution_controller.tick(loop, summary)
                except Exception as error:
                    logger.warning("[research_wait] %s: promotion check unavailable; execution continues", type(error).__name__)
                try:
                    research_worker.tick(execution_controller.configured_baseline(loop))
                except Exception as error:
                    logger.warning("[research_wait] %s: research error; account execution continues", type(error).__name__)
                try:
                    execution_controller.sync_top_mover_floor(loop, summary)
                except Exception as error:
                    logger.warning("[research_wait] %s: top-mover study sync error; account execution continues", type(error).__name__)
                try:
                    execution_controller.sync_lab_findings(loop, summary)
                except Exception as error:
                    logger.warning("[research_wait] %s: strategy-lab sync error; account execution continues", type(error).__name__)
            loop.run_once(summary)
            urgent = getattr(loop, "protection_urgent", False)
            # A slow poll can cross the opening or closing boundary.
            closing = config.timed_trailing_mode and _closing_reserve(loop._now())
            defer_background = (defer_background or urgent or closing
                                or config.timed_trailing_mode and execution_priority(loop._now()))
            if shadow is not None and not urgent:
                try:
                    moment = loop._now().astimezone(EASTERN)
                    shadow.tick(moment)
                    if performance_store and hasattr(shadow, "after_entry"):
                        ledger = performance_store.data
                        recent = [*ledger["active"].values(), *ledger["trades"][-1:]]
                        if any(datetime.fromisoformat(t["opened_at"]).astimezone(EASTERN).date() == moment.date()
                               for t in recent):
                            shadow.after_entry(moment, loop.config)
                    if not closing:
                        shadow_worker.tick(moment)
                except Exception as error:
                    logger.warning("[shadow_gap] recorder unavailable (%s)", type(error).__name__)
            if (config.timed_trailing_mode and loop.recorder is not None and isinstance(broker, WebullSandboxBroker)
                    and not loop._account_recovery_required and not loop._consecutive_errors and not urgent):
                try:
                    loop.recorder.follow_candidates(broker, loop._now(), loop._now, stream_only=defer_background)
                except Exception as error:
                    logger.warning("[research_capture_gap] %s; position management continues", type(error).__name__)
            if webull_history is not None and not loop._account_recovery_required and not defer_background:
                try:
                    collection = webull_history.tick(loop)
                    if collection["status"] not in ("cooldown", "idle", "deferred_for_trading", "deferred_for_reconciliation"):
                        logger.info("[webull_history] %s", collection)
                except Exception as error:
                    logger.warning("[webull_history_wait] %s; account execution continues", type(error).__name__)
            if pulse is not None:
                pulse.observe(loop, summary, seen_events, allow_entries, research_worker, shadow_worker,
                              defer_background, time.monotonic() - poll_start)
            seen_events = _log_events(logger, summary, seen_events, review_loggers)
            if config.timed_trailing_mode and performance_store is not None and not defer_background:
                feedback = performance_store.data.get("rolling_reviews")
                if feedback and feedback is not last_feedback:
                    try:
                        _log_rolling_reviews(review_loggers, last_feedback, feedback)
                    except Exception as error:
                        logger.warning("[rolling_review_gap] %s", type(error).__name__)
                    last_feedback = feedback
            if news_status is not None:
                news_status.tick(tuple(loop.exit_plans))
            if performance_store is not None and max_polls is None and len(summary.events) > 1000:
                del summary.events[:-1000]
                seen_events = len(summary.events)
            if loop._consecutive_errors >= loop.max_consecutive_errors:
                logger.error("halting after %s consecutive errors", loop._consecutive_errors)
                halted_on_errors = True
                break
            if max_polls is not None and summary.polls >= max_polls:
                break
            if not defer_background:
                _maybe_run_study(logger, config, data_dir, study_state_file, config_file)
            backoff = (loop._consecutive_errors or (not getattr(loop, "_account_retry_at", 0) and (
                       getattr(loop, "_rate_limit_backoff_active", False)
                       or getattr(loop, "_service_unavailable_backoff_active", False))))
            interval = _poll_interval(loop, config, poll_seconds)
            if use_events and not backoff:
                loop.wait_for_poll(interval)
            else:
                time.sleep(loop.error_backoff_seconds if backoff else interval)
    finally:
        if pulse is not None:
            pulse.close()
        if shadow is not None:
            shadow.close()
            shadow_worker.close()
        if peak_context is not None:
            peak_context.close()
        if use_events:
            loop.stop_event_stream()
        if research_worker is not None:
            research_worker.close()
        for sig, handler in previous_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        logger.info("bot stopped: %s polls, %s entries, %s exits", summary.polls, len(summary.entries), len(summary.exits))

    if halted_on_errors:
        raise RuntimeError(
            f"bot halted after {loop._consecutive_errors} consecutive poll errors"
        )

    return summary


__all__ = ["run_bot", "LOG_FILE"]


def _maybe_run_study(
    logger: logging.Logger,
    config: BotConfig,
    data_dir: str | Path,
    study_state_file: str | Path,
    config_file: str | Path,
) -> None:
    """After the close on every Nth recorded day, grade the window and self-improve."""
    if config.trade_review_enabled:
        return
    from datetime import datetime

    from .schedule import EASTERN

    now = datetime.now(EASTERN)
    session = get_trading_session(now.date())
    if session is None or now < session.market_close:
        return

    state = load_study_state(study_state_file)
    recorded_days = len(list_recorded_days(data_dir))
    studied_through = int(state.get("studied_through", 0))
    if recorded_days - studied_through < config.study_interval_days:
        return

    logger.info("study starting: %s recorded days", recorded_days)
    report = run_study(
        config,
        data_dir=data_dir,
        interval_days=config.study_interval_days,
        target_winning_days=config.study_target_winning_days,
        auto_improve=config.study_auto_improve and not config.trade_review_enabled,
        config_writer=lambda improved: write_config_file(improved, config_file),
    )
    logger.info(
        "study done: %s/%s winning days in window (target %s)",
        report.window_winning_days,
        report.window_total_days,
        config.study_target_winning_days,
    )
    if report.change_applied:
        logger.info("study improvement applied: %s", report.change_applied)
    save_study_state({"studied_through": recorded_days}, study_state_file)
