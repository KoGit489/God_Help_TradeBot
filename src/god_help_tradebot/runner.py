"""Run the bot end-to-end: connect, start the loop, and shut down cleanly.

`run_bot` wires the sandbox adapter to the monitoring loop with all research
layers on by default, persists exit plans to disk, and logs to a rotating file.
Ctrl+C stops the loop gracefully. Live mode remains locked off.
"""

from __future__ import annotations

import logging
import signal
import time
from decimal import Decimal
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable

from .broker import WebullSandboxBroker, is_service_unavailable_error
from .config import BotConfig
from .confirm import confirm_candidate
from .monitor import LoopEvent, LoopSummary, MonitorLoop
from .recorder import SessionRecorder, list_recorded_days
from .state import StateStore, EquityPerformanceStore
from .study import load_study_state, run_study, save_study_state, write_config_file
from .schedule import get_trading_session
from .topmovers import MoverListArchive

LOG_FILE = Path("bot.log")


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
        log = logger.warning if event.kind == "service_unavailable_backoff" else logger.info
        log("[%s] %s: %s", event.kind, event.symbol, event.detail)
        if review_loggers:
            kind = event.kind
            channel = "all" if kind in ("trade_completed", "trade_performance_review", "loss_refinement", "profit_reserve") else (
                "main" if kind.startswith("main_peak_") else
                "fallback" if kind.startswith("fallback_peak_") else
                "top_mover" if kind.startswith("top_mover_") else
                "top3" if kind.startswith("top3_mover_") else None
            )
            if channel and channel in review_loggers:
                review_loggers[channel].info("[%s] %s: %s", event.kind, event.symbol, event.detail)
    return len(summary.events)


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
        raise RuntimeError("daily peak mode requires the persistent execution and review ledger")
    review_loggers = {}
    if config.daily_peak_mode:
        for channel, filename in (("all", "trade_accuracy.log"), ("main", "main_peak.log"), ("fallback", "fallback_peak.log"),
                                  ("top_mover", "top_mover.log"), ("top3", "top3_mover.log")):
            review_logger = logging.getLogger(f"god_help_tradebot.review.{channel}")
            review_logger.setLevel(logging.INFO)
            review_logger.propagate = False
            for handler in list(review_logger.handlers):
                handler.close()
                review_logger.removeHandler(handler)
            handler = RotatingFileHandler(Path(log_file).parent / filename, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
            handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
            review_logger.addHandler(handler)
            review_loggers[channel] = review_logger
        logger.warning("[daily_peak_mode] sandbox only; no fixed TP/SL; 04:00-04:00 Eastern trading period on market days; "
                       "04:00-19:59 longs and shorts (limit orders outside CORE); 20:00-03:59 overnight session is buy-only "
                       "for Webull overnight-eligible symbols; backup deadline = 19:59 Eastern (16:59 on early-close days) "
                       "for shorts and non-overnight longs, 03:59 next morning for overnight-eligible longs, overrides losses; "
                       "half of each realized profit is reserved; unsupported sessions defer exits; "
                       "exact peaks and fills are not guaranteed")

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
    if config.daily_peak_mode:
        daily = performance_store.data["daily_reviews"]
        logger.info("[fallback_policy] enabled=%s inverse=%s tape_guard=%s shorts_enabled=%s main_checks_per_poll=%s",
                    loop.config.allow_fallback, loop.config.paradox_fallback, loop.config.paradox_trend_guard,
                    loop.allow_shorts, loop.config.max_confirmations_per_cycle)
        logger.info("[daily_reviews_ready] epoch=%s new_completed=%s main_graded=%s fallback_graded=%s reserve=$%s",
                    daily["started_at"], len(performance_store.data["trades"]) - daily["trade_offset"],
                    sum(result["strategy"] == "main" for result in daily["peak_results"].values()),
                    sum(result["strategy"] == "fallback" for result in daily["peak_results"].values()),
                    performance_store.data["profit_reserve_usd"])
        movers = performance_store.ensure_top_movers(loop._now())
        logger.info("[top_mover_ready] list_level=%s/4 top3_level=%s/4 graded=%s pending=%s research_floor=%s target=4/5 (persistent)",
                    performance_store.top_mover_level("list"), performance_store.top_mover_level("top3"),
                    sum(result["status"] == "graded" for result in movers["results"].values()),
                    len(performance_store.top_mover_pending()), movers["research_floor"])

    stop_requested = {"flag": False}
    research_worker = None
    execution_controller = None
    webull_history = None
    if config.research_enabled:
        from .research import ExecutionController, ResearchWorker
        if performance_store is None:
            raise ValueError("research promotion requires the account-bound performance ledger")
        root = Path(state_file).resolve().parent / "research"
        research_worker = ResearchWorker(root, Path(data_dir).resolve())
        execution_controller = ExecutionController(root)
        execution_controller.restore(loop)
        from .webull_history import WebullHistoryResearch
        if isinstance(broker, WebullSandboxBroker):
            webull_history = WebullHistoryResearch(root / "webull", broker.session.data_client.market_data.get_batch_history_bar,
                                                  broker.session.data_client)

    if config.account_price_priority or config.full_account_allocation:
        buying_power = loop._account_value()
        if buying_power is not None and Decimal(str(buying_power)).is_finite() and buying_power >= 0:
            reserve = performance_store.data["profit_reserve_usd"] if config.daily_peak_mode and performance_store else "0.00"
            logger.info("[account_buying_power] sandbox: startup buying power $%.2f (after $%s protected profit reserve "
                        "= half of realized profits; full allocation in whole-share chunks)", buying_power, reserve)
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

    summary = LoopSummary()
    seen_events = 0
    halted_on_errors = False
    try:
        if use_events:
            loop.start_event_stream()
        while max_polls is None or summary.polls < max_polls:
            if stop_requested["flag"] or (stop_flag and stop_flag()):
                logger.info("stopping after %s polls", summary.polls)
                break
            if execution_controller is not None and not loop._account_recovery_required:
                try:
                    execution_controller.tick(loop, summary)
                    research_worker.tick(loop._base_config)
                except Exception as error:
                    logger.warning("[research_wait] %s: research error; account execution continues", type(error).__name__)
                try:
                    execution_controller.sync_top_mover_floor(loop, summary)
                except Exception as error:
                    logger.warning("[research_wait] %s: top-mover study sync error; account execution continues", type(error).__name__)
            loop.run_once(summary)
            if webull_history is not None and not loop._account_recovery_required:
                try:
                    collection = webull_history.tick(loop)
                    if collection["status"] not in ("cooldown", "idle", "deferred_for_trading", "deferred_for_reconciliation"):
                        logger.info("[webull_history] %s", collection)
                except Exception as error:
                    logger.warning("[webull_history_wait] %s; account execution continues", type(error).__name__)
            seen_events = _log_events(logger, summary, seen_events, review_loggers)
            if performance_store is not None and max_polls is None and len(summary.events) > 1000:
                del summary.events[:-1000]
                seen_events = len(summary.events)
            if loop._consecutive_errors >= loop.max_consecutive_errors:
                logger.error("halting after %s consecutive errors", loop._consecutive_errors)
                halted_on_errors = True
                break
            if max_polls is not None and summary.polls >= max_polls:
                break
            _maybe_run_study(logger, config, data_dir, study_state_file, config_file)
            backoff = (loop._consecutive_errors or getattr(loop, "_rate_limit_backoff_active", False)
                       or getattr(loop, "_service_unavailable_backoff_active", False))
            interval = min(poll_seconds, 5.0) if config.daily_peak_mode and (loop.exit_plans or loop._pending_limit) else poll_seconds
            if use_events and not backoff:
                loop.wait_for_poll(interval)
            else:
                time.sleep(loop.error_backoff_seconds if backoff else interval)
    finally:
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
