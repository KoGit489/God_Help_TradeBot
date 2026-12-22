from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import tempfile
import time
from dataclasses import asdict, fields, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .backtest import ExecutionStress, _snapshot_from, load_timeline, merge_observations, research_strategy, run_research_backtest
from .config import LAB_BOUNDS, LAB_PARAMETERS, STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .execution_evidence import ENTRY_CHAIN_SECONDS, entry_book_symbols, entry_report_known, observed_borrow, observed_quote
from .logger_evidence import LOGGER_RULES, MAIN_SIDES, MODELED_FEE_PER_SHARE, main_by_side, net_pnl
from . import ranking_policy, ranking_evidence
from .risk import MAX_SHARE_REDUCTIONS, OPENING_CHUNK_LIMIT
from .worker_health import WorkerWatchdog
from .schedule import EASTERN, ENTRY_WINDOW_DESCRIPTION, entry_window_open, order_window_open
from .screen import reach_ready
from .selection_policy import SELECTION_POLICY_RULES
from .state import replace_state_file


BOUNDS = {"max_limit_slippage_percent": (0.1, 0.5), "entry_chase_polls": (1, 4), "exit_chase_polls": (1, 4)}
SIGNAL_BOUNDS = {"selection_profile": (0, 2), "confirmation_profile": (0, 2)}
LAB_FINDINGS_VERSION = 7
MINIMUMS = {"training": 100, "validation": 50, "holdout": 30, "shadow": 30}
# The recorded tier works at roughly one trade a day, so its trade quotas are small but each stage is stricter
# (every fold, the holdout and every stress scenario individually; effect size; seeded bootstrap; forward shadow).
RECORDED_MINIMUMS = {"training": 20, "validation": 10, "holdout": 8, "shadow": 8}
RECORDED_GATES = {"min_eligible_days": 10, "min_interval_days": 5, "min_effect_bps": 5.0, "bootstrap_resamples": 2000,
                  "max_shadow_days": 60, "max_training_days": 60, "search_every_days": 5}
RUN_BUDGET_SECONDS = 240
EXECUTION_RULES = "joint-selection-execution-v44"
MIN_MAIN_TRADES = 5  # one complete main logger batch per evaluation period
MIN_SIDE_PERIODS = 2  # across the three walk-forward periods, holdout and prospective shadow
TERMINAL_STAGES = ("promoted", "rolled_back", "rejected_validation", "rejected_holdout", "rejected_significance",
                   "rejected_stress", "rejected_shadow", "promotion_unapplied")
# Every promotion must survive each scenario, including thin books while entries are open.
STRESS_SCENARIOS = (
    ExecutionStress(spread_multiplier=2, slippage_bps=10),
    ExecutionStress(partial_fraction=0.5, reject_every=7),
    ExecutionStress(outage_every=5, disable_borrow=True),
    ExecutionStress(reject_stops=True, slippage_bps=10),
    # Webull may refuse the take-profit/stop-loss combo; the bot must degrade to a plain broker stop.
    ExecutionStress(reject_brackets=True, slippage_bps=10),
    ExecutionStress(throttle_brackets=2),
    ExecutionStress(share_limit=4_999),
    # The usual $100k cannot reach the 199,999-share ceiling on in-band stocks.
    ExecutionStress(share_limit=99_999, capital_multiplier=10),
    ExecutionStress(entry_spread_multiplier=3, entry_partial_fraction=0.25, slippage_bps=10),
)
POLICY = {"version": 15, "ranking": ranking_policy.POLICY, "approved": True, "bounds": {key: list(value) for key, value in BOUNDS.items()},
          "minimum_trades": MINIMUMS, "requires_positive_net_pnl": True, "no_worse_drawdown": True,
          "execution_only": False, "requires_flat_promotion": True,
          "signal_bounds": {key: list(value) for key, value in SIGNAL_BOUNDS.items()},
          "objective_order": ["main_realized_target_rate", "fallback_realized_target_rate",
                              "profitable_closing_misses", "net_fraction_of_target_on_misses", "net_pnl"],
          "signal_rules": SELECTION_POLICY_RULES, "logger_target": {
              "rules": LOGGER_RULES, "wins": 4, "batch": 5, "all_four": True,
              "main_entry_adaptation": {"distinct_main_sessions": 5, "min_net_wins": 4},
              "fallback": {"net_wins": True, "positive_expectancy": True, "min_out_of_sample": 5,
                           "min_periods": MIN_SIDE_PERIODS, "probation_trades": 5,
                           "realized_4pct_per_direction": True, "require_realized_target_in_probation": True,
                           "preserve_target_and_closing_objectives": True,
                           "no_rate_or_expectancy_regression": True, "min_per_direction": 5, "min_periods_per_direction": MIN_SIDE_PERIODS,
                           "modeled_fee_per_share": str(MODELED_FEE_PER_SHARE)}},
          "bracket": {"min_main_trades": MIN_MAIN_TRADES, "no_target_rate_regression": True,
                      "out_of_sample_per_side": {"min_main_trades": MIN_MAIN_TRADES, "min_periods": MIN_SIDE_PERIODS,
                                                 "positive_net": True, "realized_30pct": True,
                                                 "no_target_rate_or_sample_regression": True},
                      "require_realized_30pct_in_training_and_shadow": True, "require_same_session_exit": True},
          "recorded": {"minimum_trades": RECORDED_MINIMUMS, **RECORDED_GATES, "folds": 3, "borrow_required_for_shorts": True,
                       "diagnostic_paths_may_promote": False, "baseline_decisions_must_match": True, "require_stage_books": True}}


def execution_grid(config: BotConfig) -> tuple:
    if config.timed_trailing_mode:
        return (("selection_profile", (0, 1, 2)), ("confirmation_profile", (0, 1, 2)), ("exit_chase_polls", (1, 2, 4)))
    return (("max_limit_slippage_percent", (0.1, 0.3, 0.5)), ("entry_chase_polls", (1, 2, 4)), ("exit_chase_polls", (1, 2, 4)))


def research_parameters(config: BotConfig) -> dict[str, Any]:
    joint = (*SIGNAL_BOUNDS, *ranking_policy.KEYS) if config.timed_trailing_mode else ()
    return {key: getattr(config, key) for key in (*BOUNDS, *joint)}


def research_variants(config: BotConfig) -> list[dict[str, Any]]:
    from itertools import product
    base = research_parameters(config)
    grid = execution_grid(config)
    if config.timed_trailing_mode:
        return [trial for values in product(*(values for _, values in grid))
                if (trial := {**base, **dict(zip((name for name, _ in grid), values))}) != base]
    return [{**base, name: value} for name, values in grid for value in values if value != base[name]]


class _BudgetExceeded(Exception):
    """The run's replay time budget is spent; every finished replay is cached and the next run resumes."""


def write_json(path: Path, payload: Any, *, compact: bool = False) -> None:
    """Atomically write JSON; compact pages keep multi-year bar archives inside the storage budget."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    text = (json.dumps(payload, separators=(",", ":"), allow_nan=False) if compact
            else json.dumps(payload, indent=2, allow_nan=False))
    temporary.write_text(text + "\n", encoding="utf-8")
    replace_state_file(temporary, path)


def read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _config_from(payload: Any, fallback: BotConfig | None = None) -> BotConfig:
    """A BotConfig from a stored dict; keys this version no longer has (an older research directory) are ignored."""
    if not isinstance(payload, dict):
        return fallback if fallback is not None else BotConfig()
    known = {field.name for field in fields(BotConfig)}
    return BotConfig(**{key: value for key, value in payload.items() if key in known})


def _archive_report(root: Path, name: str, payload: Any) -> Path:
    """Keep `payload` under reports/ without ever overwriting a different earlier archive of the same name."""
    path = root / "reports" / f"{name}.json"
    try:
        existing = read_json(path)
    except ValueError:
        existing = None
    if path.exists() and existing != payload:
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:8]
        path = path.with_name(f"{name}-{digest}.json")
    write_json(path, payload)
    return path


def valid_parameters(parameters: Any) -> bool:
    bounds = {**BOUNDS, **SIGNAL_BOUNDS}
    if not isinstance(parameters, dict):
        return False
    fields = set(parameters)
    if fields == set(bounds) | set(ranking_policy.KEYS):
        if not ranking_policy.valid(parameters):
            return False
        fields = set(bounds)
    # Legacy shapes may still be present in an older ledger. A current
    # promotion additionally requires an exact match to research_parameters.
    return fields in (set(BOUNDS), set(bounds)) and all(
        type(parameters[key]) in (int, float) and bounds[key][0] <= parameters[key] <= bounds[key][1]
        and (key == "max_limit_slippage_percent" or type(parameters[key]) is int) for key in fields
    )


def compatible_parameters(config: BotConfig, parameters: Any) -> bool:
    return (valid_parameters(parameters) and set(parameters) == set(research_parameters(config))
            and (not config.timed_trailing_mode or all(
                parameters[key] == getattr(config, key) for key in BOUNDS if key != "exit_chase_polls")))


def entry_policy(config: BotConfig) -> dict[str, Any]:
    from . import candidate_quality
    from .exits import FALLBACK_STOP, FALLBACK_TARGET
    from .fallback import FALLBACK_RULES
    from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
    from .selection_signals import REACH_RULES
    from .topmovers import MOVER_RANK_RULES
    return {"strategy_epoch": STRATEGY_EPOCH, "min_price": config.min_symbol_price, "max_price": config.max_symbol_price,
            "entry_window": ENTRY_WINDOW_DESCRIPTION if config.timed_trailing_mode else "regular",
            "fallback": {"rules": FALLBACK_RULES, "stop": float(FALLBACK_STOP), "target": float(FALLBACK_TARGET),
                         "starts_et": "09:45", "relax_et": "10:30", "mandatory_et": "11:00"}
            if config.timed_trailing_mode else None,
            "ranking_trials": ranking_policy.POLICY if config.timed_trailing_mode else None,
            "opening_ranking": candidate_quality.RULES if config.timed_trailing_mode else None,
            "quality": dict(rules=candidate_quality.RULES, max_discount=candidate_quality.MAX_DISCOUNT,
                            fallback_veto=False, bracket_comparison="research_only")
            if config.timed_trailing_mode else None,
            "chunk_at_opposing_depth": False,
            "decision_trace_version": 1 if config.timed_trailing_mode else None,
            "initial_chunk_limit": OPENING_CHUNK_LIMIT if config.timed_trailing_mode else None,
            "share_limit_reductions": MAX_SHARE_REDUCTIONS if config.timed_trailing_mode else 0,
            "main_reach_gate": {"rules": REACH_RULES, "min_prior_session_range": REACH_MIN_PRIOR_RANGE,
                                "min_premarket_range": REACH_MIN_PREMARKET_RANGE,
                                "main_sides": list(MAIN_SIDES) if config.allow_shorts else ["long"]}
            if config.timed_trailing_mode else None,
            "spread_cap_enabled": config.spread_cap_enabled,
            "max_spread_percent": config.max_spread_percent if config.spread_cap_enabled else None,
            "fallback_max_spread_percent": config.fallback_max_spread_percent if config.spread_cap_enabled else None,
            "mover_rank_rules": MOVER_RANK_RULES, "affordability": "simulated buying power including market-order headroom"}


def fixed_fingerprint(config: BotConfig) -> str:
    from .selection_signals import REACH_RULES, SELECTION_RULES
    fixed = {key: value for key, value in asdict(config).items()
             if key not in BOUNDS and key not in SIGNAL_BOUNDS and key not in ranking_policy.KEYS and key not in LAB_PARAMETERS}
    fixed["signal_rules"] = SELECTION_POLICY_RULES
    fixed["execution_rules"] = EXECUTION_RULES
    fixed["selection_rules"] = SELECTION_RULES
    if config.timed_trailing_mode:
        from .exits import BRACKET_RULES
        from .fallback import FALLBACK_RULES
        from .topmovers import MOVER_RANK_RULES
        fixed["logger_rules"] = LOGGER_RULES
        fixed["fallback_rules"] = FALLBACK_RULES
        fixed["bracket_rules"] = BRACKET_RULES
        fixed["reach_rules"] = REACH_RULES
        from .screen import REACH_MIN_PREMARKET_RANGE, REACH_MIN_PRIOR_RANGE
        fixed["reach_gate"] = [REACH_MIN_PRIOR_RANGE, REACH_MIN_PREMARKET_RANGE, *MAIN_SIDES]
        fixed["strategy_epoch"] = STRATEGY_EPOCH
        fixed["mover_rank_rules"] = MOVER_RANK_RULES
    return hashlib.sha256(json.dumps(fixed, sort_keys=True).encode()).hexdigest()


def _candidate_version(parameters: dict[str, Any], dataset: str, fixed: str) -> str:
    identity = [EXECUTION_RULES, fixed, dataset, parameters]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]


def _entry_days(steps: list[dict[str, Any]], config: BotConfig) -> list[date]:
    days = set()
    for step in steps:
        when = datetime.fromisoformat(step["time"]).astimezone(EASTERN)
        if step.get("snapshots") and when.date() not in days and order_window_open(when):
            if not config.timed_trailing_mode or entry_book_symbols(step["snapshots"], step["quotes"], when, config):
                days.add(when.date())
    return sorted(days)


def _day(step: dict[str, Any]) -> str:
    return datetime.fromisoformat(step["time"]).astimezone(EASTERN).date().isoformat()


def merge_steps(paths: list[Path], *, now: datetime, max_bytes: int = 128_000_000) -> list[dict[str, Any]]:
    if sum(path.stat().st_size for path in paths) > max_bytes:
        raise ValueError("dataset exceeds bounded replay memory budget; partition it before research")
    return merge_observations((step for path in paths for step in load_timeline(path)), now=now)


def _refresh_replay_features(webull: Path, archive: Any, steps: list[dict[str, Any]], now: datetime) -> dict[str, Any]:
    if not steps:
        return {"status": "deferred_no_timeline"}
    from .history_bundle import sha256

    bars = webull / "bars"
    sources = hashlib.sha256(EXECUTION_RULES.encode())
    for symbol_dir in sorted(bars.glob("*-M5")):
        pages = sorted(symbol_dir.glob("*.json"))
        if not pages:
            continue
        symbol = symbol_dir.name[:-3]
        for kind in ("capital_flow", "analysts", "news", "orderflow"):
            path = archive.root / kind / f"{symbol}.json"
            if path.exists():
                pages.append(path)
        for path in pages:
            sources.update(json.dumps([path.relative_to(webull).as_posix(), sha256(path)]).encode())
    fingerprint = sources.hexdigest()
    output = webull / "reconstructed-features.jsonl"
    coverage = output.with_suffix(".coverage.json")
    cache_file = output.with_suffix(".cache.json")
    cache = read_json(cache_file, {})
    # A bar that completes after the previous export cannot affect an earlier replay step.
    # A later timeline, corrected dated inputs, or altered/deleted outputs must rebuild.
    if (cache.get("sources") == fingerprint
            and datetime.fromisoformat(steps[-1]["time"]) <= datetime.fromisoformat(cache["through"]) <= now
            and output.is_file() and coverage.is_file() and sha256(output) == cache["output"]
            and sha256(coverage) == cache["coverage"]):
        return {"status": "unchanged_for_timeline", "rows": cache["rows"]}
    rows = archive.export_bar_features(bars, output, now=now)
    write_json(cache_file, {"sources": fingerprint, "through": now.isoformat(), "rows": rows,
                            "output": sha256(output), "coverage": sha256(coverage)})
    return {"status": "rebuilt", "rows": rows}


def audit_dataset(directory: Path, now: datetime, config: BotConfig, *, webull: Path | None = None,
                  refresh_features: bool = False) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    from .history_bundle import check_provenance, members
    from .historical_inputs import HistoricalInputArchive

    manifest = read_json(directory / "manifest.json", {})
    reasons = []
    for key in ("dataset_id", "source", "source_ref", "point_in_time", "includes_delisted", "corporate_actions_complete"):
        valid = isinstance(manifest.get(key), str) and bool(manifest[key].strip()) if key in ("dataset_id", "source", "source_ref") else manifest.get(key) is True
        if not valid:
            reasons.append(f"missing verified manifest declaration: {key}")
    paths, sidecars = members(directory, manifest)
    steps = merge_steps(paths, now=now)
    by_symbol, hashes = check_provenance(manifest, directory, paths, sidecars, steps, now, reasons)
    webull = webull if webull is not None else directory.parent / "webull"
    archive = HistoricalInputArchive(webull / "inputs" / "archive")
    feature_file = webull / "reconstructed-features.jsonl"
    feature_export = (_refresh_replay_features(webull, archive, steps, now) if refresh_features
                      else {"status": "not_requested"})
    augmented = archive.overlay_steps(steps, feature_file, overlay_actions=False)
    from .selection_signals import SelectionArchive, completed_backfill
    selection_archive = SelectionArchive(webull / "bars", supplemental=webull / "forward-bars",
                                         backfill=completed_backfill(webull))
    augmented += selection_archive.overlay(steps)
    if not steps:
        reasons.append("no historical timeline")
    days = _entry_days(steps, config)
    if not days:
        reasons.append("no regular-session entry observations")
    maximum_available = manifest.get("coverage_mode") == "maximum_available"
    coverage_sufficient = False
    if maximum_available:
        coverage_sufficient = (len(days) >= 90 and manifest.get("available_window_verified") is True
                               and manifest.get("available_start") == str(days[0])
                               and manifest.get("available_end") == str(days[-1])
                               and days[-1] >= (now - timedelta(days=7)).date())
        if not coverage_sufficient:
            reasons.append("maximum-available window is unverified or has fewer than 90 trading dates")
    else:
        import calendar
        cutoff = now.date().replace(year=now.year - 5, day=min(now.day, calendar.monthrange(now.year - 5, now.month)[1]))
        coverage_sufficient = bool(len(days) >= 1000 and days[0] <= cutoff and days[-1] >= (now - timedelta(days=7)).date())
        if not coverage_sufficient:
            reasons.append("five-year trading-day coverage unavailable")
    if not any(delisted is not None and delisted <= now.astimezone(EASTERN).date() for _, delisted, _ in by_symbol.values()):
        reasons.append("point-in-time delisted universe unavailable")
    signal_counts = {name: 0 for name in ("capital_flow", "analysts", "news", "patterns", "orderflow")}
    selection_counts = {"same_time_relative_volume": 0, "market_relative_strength": 0}
    reach_counts = {"measured": 0, "ready": 0}
    fields = {"capital_flow": "large_flow_ratio", "analysts": "analyst_buy_ratio", "news": "news_article_count", "patterns": "pattern_score", "orderflow": "orderflow_score"}
    executable_quotes = 0
    borrow_observed = 0
    unmatched_quotes = missing_borrow = 0
    for step in steps:
        when = datetime.fromisoformat(step["time"]).astimezone(EASTERN)
        entry_window = entry_window_open(when) if config.timed_trailing_mode else order_window_open(when)
        roster = {s["symbol"] for s in step["snapshots"]}
        candidates = (entry_book_symbols(step["snapshots"], step["quotes"], when, config)
                      if config.timed_trailing_mode else roster)
        for row in step["snapshots"]:
            try:
                snapshot = _snapshot_from(row, when=when)
                for field in selection_counts:
                    selection_counts[field] += int(entry_window and snapshot.symbol in candidates
                                                   and getattr(snapshot, field) is not None)
                if entry_window and snapshot.symbol in candidates:
                    reach_counts["measured"] += int(snapshot.reach_rules is not None)
                    reach_counts["ready"] += int(reach_ready(snapshot))
                if not all(math.isfinite(v) for v in (snapshot.price, snapshot.change_percent, snapshot.day_high,
                                                       snapshot.day_low, snapshot.bid, snapshot.ask)) or snapshot.price <= 0:
                    raise ValueError("invalid candidate price")
            except (KeyError, ValueError, TypeError, OverflowError):
                reasons.append("invalid point-in-time candidate snapshot")
        for symbol in roster | {q["symbol"] for q in step["quotes"]} | set(step["confirmations"]) | set(step["borrow"]):
            if symbol not in by_symbol:
                reasons.append("historical candidate absent from point-in-time universe")
            else:
                listed, delisted, known = by_symbol[symbol]
                if when < known or when.date() < listed or (delisted and when.date() > delisted):
                    reasons.append("candidate outside verified listing interval")
        books = set()
        for quote in step["quotes"]:
            try:
                values = [float(quote.get(key, 0)) for key in ("bid", "ask", "last")]
            except (ValueError, TypeError):
                values = []
            if len(values) != 3 or not all(math.isfinite(value) and value > 0 for value in values) or values[0] > values[1]:
                reasons.append("invalid quote prices")
            if observed_quote(quote, when) is not None:
                executable_quotes += int(entry_window and (not config.timed_trailing_mode or quote["symbol"] in candidates))
                books.add(quote["symbol"])
        if entry_window:
            known_borrow = {symbol for symbol, row in step["borrow"].items() if observed_borrow(row, when) is not None}
            borrow_observed += len(candidates & known_borrow)
            missing_borrow += len(candidates - known_borrow)
            requiring_depth = ({row["symbol"] for row in step["snapshots"] if type(row.get("price")) in (int, float)
                                and config.accepts_price(row["price"])} if config.timed_trailing_mode else roster)
            unmatched_quotes += len(requiring_depth - books)
        for symbol, reports in step["confirmations"].items():
            for direction, report in reports.items():
                if not report.get("asof"):
                    reasons.append("historical signal timestamp unavailable")
                    continue
                if not entry_report_known(report, when, max_age_seconds=ENTRY_CHAIN_SECONDS if config.timed_trailing_mode else None):
                    reasons.append("future or unverified signal timestamp")
                if (direction not in ("bullish", "bearish") or type(report.get("signals_present")) is not int
                        or report["signals_present"] < 0 or not isinstance(report.get("passed"), bool)
                        or type(report.get("score")) not in (int, float) or not math.isfinite(report["score"])):
                    reasons.append("invalid historical confirmation")
                for group, field in fields.items():
                    if group == "analysts" and direction == "bearish":
                        field = "analyst_sell_ratio"
                    value = report.get(field)
                    signal_counts[group] += int(entry_window and symbol in candidates and type(value) in (int, float)
                                                and math.isfinite(value) and (field != "news_article_count" or value > 0))
    if not executable_quotes:
        reasons.append("executable quote-depth data unavailable")
    if unmatched_quotes:
        reasons.append("entry candidates missing fresh same-symbol observed trade and two-sided depth")
    if not all(signal_counts.values()):
        reasons.append("one or more historical signal groups unavailable; never fabricated")
    if config.daily_peak_mode and not all(selection_counts.values()):
        reasons.append("matched-time volume or market-relative strength evidence unavailable")
    if config.allow_shorts and (not borrow_observed or missing_borrow):
        reasons.append("point-in-time borrow availability unavailable")
    fingerprint = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode())
    fingerprint.update(json.dumps(hashes, sort_keys=True).encode())
    for chunk in json.JSONEncoder(sort_keys=True, allow_nan=False).iterencode(steps):
        fingerprint.update(chunk.encode())
    return {"ready": not reasons, "reasons": sorted(set(reasons)), "dataset_id": manifest.get("dataset_id"),
            "source": manifest.get("source"), "first_day": str(days[0]) if days else None,
            "last_day": str(days[-1]) if days else None, "trading_days": len(days), "symbols": len(by_symbol),
            "signal_observations": signal_counts, "executable_quotes": executable_quotes,
            "selection_signal_observations": selection_counts,
            # Informational: a day without reach-ready contenders is a fallback day, not missing data.
            **({"reach_observations": reach_counts} if config.timed_trailing_mode else {}),
            **({"entry_policy": entry_policy(config)} if config.timed_trailing_mode else {}),
            "entry_candidates_without_depth": unmatched_quotes, "borrow_observations": borrow_observed,
            "entry_candidates_without_borrow": missing_borrow, "verified_file_hashes": hashes if hashes == manifest.get("sha256") else {},
            "provenance_scope": "Local hashes and dated source references checked; vendor authenticity and completeness require operator verification.",
            "historical_fields_augmented": augmented, "feature_export": feature_export,
            "coverage_mode": "maximum_available" if maximum_available else "five_years", "coverage_sufficient": coverage_sufficient,
            "fingerprint": fingerprint.hexdigest()}, steps


def _verified_sides(result: dict[str, Any]) -> bool:
    """Reconcile both tiers to a single same-session trade and rebuild the main directional totals."""
    try:
        rows = result["logger_evidence"]["rows"]
        days = [row["day"] for row in rows]
        if (len(days) != len(set(days))
                or set(days) != {day for day, info in result["by_day"].items() if info["trades"]}):
            return False
        for row in rows:
            day = result["by_day"][row["day"]]
            if (day["trades"] != 1 or type(row["net_pnl"]) not in (int, float)
                    or not math.isfinite(row["net_pnl"]) or row["net_pnl"] != day["net_pnl"]):
                return False
            if row["main"] and (row["direction"] not in MAIN_SIDES
                    or any(type(row[key]) is not bool for key in ("target", "realized_target", "stopped"))
                    or (row["target"] and row["stopped"]) or (row["realized_target"] and not row["win"])):
                return False
        sides = main_by_side(rows)
        return (sides == result["main_by_side"]
                and result.get("fallback_trades", 0) == sum(not row["main"] for row in rows)
                and sum(group["trades"] for group in sides.values()) == result["main_trades"]
                and all(sum(group[key] for group in sides.values()) == result[key]
                        for key in ("target_exits", "realized_targets", "stop_exits")))
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return False


def target_comparison(baseline: dict[str, Any], candidate: dict[str, Any], *, improvement: bool) -> bool:
    """Both the rate of target triggers and the rate of whole-trade +30% gross returns must hold up."""
    for result in (baseline, candidate):
        main = result.get("main_trades")
        if (type(main) is not int or main < MIN_MAIN_TRADES or main != result["logger_evidence"]["metrics"]["list"]["samples"]
                or result.get("on_time_exit_rate") != 1 or result.get("missed_exit_windows") or not _verified_sides(result)):
            return False
        for count, rate in (("target_exits", "target_rate"), ("realized_targets", "realized_target_rate")):
            hits = result.get(count)
            if (type(hits) is not int or not 0 <= hits <= main or type(result.get(rate)) not in (int, float)
                    or result[rate] != hits / main):
                return False
    from .target_objective import holds_up, objectives
    prior, trial = (objectives(r["logger_evidence"]["rows"]) for r in (baseline, candidate))
    if any(not holds_up(prior[tier], trial[tier]) for tier in prior):
        return False
    if improvement and trial["fallback"]["trades"] >= 5 and not trial["fallback"]["realized_targets"]:
        return False
    return (candidate["target_rate"] >= baseline["target_rate"]
            and candidate["realized_target_rate"] >= baseline["realized_target_rate"]
            and (not improvement or candidate["realized_targets"] > 0))


def acceptable(baseline: dict[str, Any], candidate: dict[str, Any], minimum: int, *, improvement: bool = True,
               logger_targets: bool = False, stressed: bool = False) -> bool:
    if logger_targets:
        from .decision_trace import reliable
        if not reliable(baseline, baseline=not stressed) or not reliable(candidate):
            return False
        from .logger_evidence import logger_comparison
        if (not logger_comparison(baseline, candidate)
                or not target_comparison(baseline, candidate, improvement=improvement)
                or any(result.get("review_seed_gaps") for result in (baseline, candidate))):
            return False
    keys = ("net_pnl", "drawdown", "loss_severity", "on_time_exit_rate", "win_rate")
    if any(not isinstance(result, dict) or any(not math.isfinite(float(result.get(key, float("nan")))) for key in keys)
           or result.get("errors") or result.get("missing_signals") or result.get("open_exposure")
           or result.get("entry_quote_gaps") or result.get("peak_input_gaps") or result.get("truncated_peak_replay")
           or result.get("exit_quote_gaps") or result.get("truncated_exit_replay")
           or result.get("borrow_gaps")
           or result.get("trades", 0) < minimum for result in (baseline, candidate)):
        return False
    # Fills outrank profit: a setting that gets fewer orders filled than the baseline is never an improvement.
    return (candidate["net_pnl"] > 0 and candidate["trades"] >= baseline["trades"]
            and (candidate["net_pnl"] > baseline["net_pnl"] if improvement else candidate["net_pnl"] >= baseline["net_pnl"])
            and candidate["drawdown"] <= baseline["drawdown"] and candidate["loss_severity"] <= baseline["loss_severity"]
            and 0 <= baseline["on_time_exit_rate"] <= candidate["on_time_exit_rate"] <= 1
            and 0 <= baseline["win_rate"] <= candidate["win_rate"] <= 1)


def _same_replay(reference: dict[str, Any], base: BotConfig, config: BotConfig) -> bool:
    """Whether replaying `config` provably repeats the cached replay of `base`.

    A chase knob only acts once an order has rested that many polls, and the slippage buffer only prices
    orders, so a replay whose orders never reached the knobs' thresholds cannot differ. Anything unprovable replays.
    """
    knobs = {key: getattr(config, key) for key in BOUNDS}
    if asdict(replace(base, **knobs)) != asdict(config):
        return False
    counters = [reference.get(key) for key in ("order_attempts", "max_entry_waits", "max_exit_waits")]
    if not all(type(value) is int for value in counters):
        return False
    if reference["order_attempts"] == 0:
        return True
    if config.max_limit_slippage_percent != base.max_limit_slippage_percent:
        return False
    if config.exit_chase_polls != base.exit_chase_polls and min(config.exit_chase_polls, base.exit_chase_polls) <= reference["max_exit_waits"]:
        return False
    return config.entry_chase_polls == base.entry_chase_polls or min(
        max(1, config.entry_chase_polls), max(1, base.entry_chase_polls)) > reference["max_entry_waits"]


class ResearchPipeline:
    def __init__(self, root: str | Path, live_data: str | Path,
                 evaluator: Callable = run_research_backtest, *, clock: Callable[[], float] = time.monotonic,
                 budget_seconds: float = RUN_BUDGET_SECONDS) -> None:
        self.root = Path(root).resolve()
        self.live_data = Path(live_data).resolve()
        if self.root == Path.cwd().resolve() or (self.root / "equity_performance.json").exists():
            raise ValueError("research state must be isolated from the account execution directory")
        self.root.mkdir(parents=True, exist_ok=True)
        self.evaluator = evaluator
        self.clock = clock
        self.budget_seconds = budget_seconds
        self.started = clock()
        self.deadline = float("inf")
        self.activity = ""
        self.history_audit: dict[str, Any] | None = None
        self.work: dict[str, Any] = {}
        self._store: Any = None
        self._cache: Any = None

    @property
    def store(self) -> Any:
        if self._store is None:
            from .recorded_history import RecordedStore
            self._store = RecordedStore(self.root, self.live_data)
        return self._store

    @property
    def cache(self) -> Any:
        if self._cache is None:
            from .recorded_history import ReplayCache
            self._cache = ReplayCache(self.root / "replay-cache.jsonl", EXECUTION_RULES)
        return self._cache

    def initialize(self, config: BotConfig) -> None:
        self._migrate_policy()
        config = research_strategy(config)
        try:
            previous = read_json(self.root / "baseline.json")
        except ValueError:
            previous = None
        # Preserve frozen execution knobs, not stale strategy parameters.
        if not isinstance(previous, dict) or fixed_fingerprint(_config_from(previous)) != fixed_fingerprint(config):
            write_json(self.root / "baseline.json", asdict(config))

    def _migrate_policy(self) -> None:
        """Write the approved policy; upgrade (archiving the old one) a policy.json from an older version.

        Anything else that differs (unreadable, edited at the same version, newer) is left alone: `_run` then
        reports blocked_policy instead of silently overwriting an operator's decision.
        """
        path = self.root / "policy.json"
        if not path.exists():
            write_json(path, POLICY)
            return
        try:
            current = read_json(path)
        except ValueError:
            return
        if current == POLICY or not isinstance(current, dict) or type(current.get("version")) is not int \
                or current["version"] >= POLICY["version"]:
            return
        _archive_report(self.root, f"policy-v{current['version']}", current)
        write_json(path, POLICY)
        try:
            promotion = read_json(self.root / "promotion.json")
        except ValueError:
            promotion = None
        if isinstance(promotion, dict) and promotion.get("policy") != POLICY:
            _archive_report(self.root, f"promotion-{promotion.get('version', 'unversioned')}-old-policy", promotion)
            (self.root / "promotion.json").unlink(missing_ok=True)

    def evaluate(self, steps: list[dict[str, Any]], config: BotConfig, stress: ExecutionStress | None = None) -> dict[str, Any]:
        self.work["replays"] = self.work.get("replays", 0) + 1
        with tempfile.TemporaryDirectory(prefix="replay-", dir=self.root) as directory:
            return self.evaluator(steps, config, Path(directory), stress,
                                  **({"logger_data": self.live_data} if config.timed_trailing_mode else {}))

    def _replay_key(self, entry: dict[str, Any], config: BotConfig, stress: ExecutionStress | None) -> str:
        return self.cache.key(entry["hash"], entry.get("feature_hash"), entry.get("compact_version"), asdict(config), fixed_fingerprint(config),
                              asdict(stress) if stress else None, "recorded")

    def replay_day(self, day: str, config: BotConfig, stress: ExecutionStress | None = None,
                   baseline: BotConfig | None = None) -> dict[str, Any]:
        """One recorded day's replay result, from the cache when the same day/config/stress/rules ran before.

        A candidate that differs from `baseline` only in settings the baseline's replay never reached (no order
        waited long enough for the chase knob to act) cannot replay differently, so it reuses that result.
        """
        entry = self.store.days_index[day]
        key = self._replay_key(entry, config, stress)
        cached = self.cache.get(key)
        if cached is not None:
            self.work["cache_hits"] += 1
            return cached
        label = f"{day}:{str(entry['hash'])[:16]}"
        if baseline is not None and baseline != config:
            reference = self.cache.get(self._replay_key(entry, baseline, stress))
            if reference is not None and _same_replay(reference, baseline, config):
                self.work["skipped"] += 1
                self.cache.put(key, label, reference)
                return reference
        if self.clock() >= self.deadline:
            raise _BudgetExceeded(day)
        self.work["replays"] += 1
        with tempfile.TemporaryDirectory(prefix="replay-", dir=self.root) as directory:
            result = self.evaluator(self.store.steps(day), config, Path(directory), stress, recorded=True)
        self.cache.put(key, label, result)
        return result

    def prune_cache(self) -> None:
        labels = {f"{item['day']}:{item['fingerprint']}" for item in self.store.days()}
        windows = [entry["day"] for entry in self.cache.items.values() if entry["day"].startswith("window:")]
        # A prospective trial reuses two continuous replays per prefix. The
        # Strategy Lab shares this cache for its baseline and stress tests.
        keep = max(100, 2 * RECORDED_GATES["max_shadow_days"] + 1 + len(STRESS_SCENARIOS))
        labels.update(windows[-keep:])
        # Interleaved daily lab runs should not evict the early prefixes of
        # a long trial. Bound these separately as well as the overall tail.
        shadow = [label for label in windows if label.startswith("window:shadow:")]
        labels.update(shadow[-2 * RECORDED_GATES["max_shadow_days"]:])
        if self.cache.dirty or any(entry["day"] not in labels for entry in self.cache.items.values()):
            self.cache.rewrite(labels)

    def replay_window(self, days: list[str], config: BotConfig, stress: ExecutionStress | None = None, *,
                      starting_cash: float = 100000) -> dict[str, Any]:
        """Replay a contiguous recorded window without resetting cash or overnight positions."""
        from itertools import chain

        if not days:
            raise ValueError("a recorded replay window needs days")
        members = [item for item in self.store.days() if min(days) <= item["day"] <= max(days)]
        if not set(days) <= {item["day"] for item in members}:
            raise ValueError("recorded window lost a required day")
        stamps = [(item["day"], item["hash"], item["compact_version"], item["fingerprint"]) for item in members]
        from .market_context import load_sectors
        key = self.cache.key(stamps, asdict(config), fixed_fingerprint(config), asdict(stress) if stress else None,
                             starting_cash, "continuous-with-attempts-v4", load_sectors(self.live_data))
        cached = self.cache.get(key)
        if cached is not None:
            self.work["cache_hits"] = self.work.get("cache_hits", 0) + 1
            return cached
        if self.clock() >= self.deadline:
            raise _BudgetExceeded("continuous recorded replay")
        self.work["replays"] = self.work.get("replays", 0) + 1
        with tempfile.TemporaryDirectory(prefix="replay-", dir=self.root) as directory:
            result = self.evaluator(chain.from_iterable(self.store.steps(item["day"]) for item in members),
                                    config, Path(directory), stress, recorded=True, starting_cash=starting_cash,
                                    **({"logger_data": self.live_data} if config.timed_trailing_mode else {}))
        prefix = "window:shadow:" if self.activity == "replaying the forward shadow" else "window:"
        self.cache.put(key, prefix + key, result)
        return result

    def save(self, state: dict[str, Any], status: str, **details: Any) -> dict[str, Any]:
        if not status.startswith("blocked_"):
            state["stage"] = status
        if "budget_seconds" in self.work:
            self.work["seconds"] = round(self.clock() - self.started, 1)
            if not self.work["replays"] and self.work.get("cache_hits") and not self.work.get("reuse"):
                self.work["reuse"] = "cached_replays"
        state.update(status=status, work=self.work, **details)
        from .validation_health import forecast
        if state.get("tier") == "recorded":
            state["validation_progress"] = forecast(state)
        write_json(self.root / "state.json", state)
        # The price study is report-only. No research state or promotion consumes it.
        from .historical_study import summary
        prices = summary(self.root / "webull")
        from .shadow_study import summary as shadow_summary
        parallel = shadow_summary(self.root)
        write_json(self.root / "report.json", {**state,
                                               **({"historical_prices": prices} if prices else {}),
                                               **({"parallel_research": parallel} if parallel else {})})
        return state

    def run(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        if os.name != "posix":
            return self._run_exclusive(now)
        # On the VPS the OS releases this guard even after a kill or reboot.
        # Serialize stale PID recovery as well as the entire research run.
        import fcntl
        guard = os.open(self.root, os.O_RDONLY)
        try:
            try:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"status": "worker_already_running"}
            lock = self.root / ".worker-lock"
            if lock.is_file() and not lock.is_symlink():
                pid = lock.read_text().strip()
                if pid.isascii() and pid.isdigit() and 0 < int(pid) <= 2**31 - 1:
                    try:
                        os.kill(int(pid), 0)  # existence check only, never signal the process
                    except ProcessLookupError:
                        lock.unlink(missing_ok=True)
                    except PermissionError:
                        pass
            return self._run_exclusive(now)
        finally:
            os.close(guard)

    def _run_exclusive(self, now: datetime) -> dict[str, Any]:
        lock = self.root / ".worker-lock"
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return {"status": "worker_already_running"}
        os.write(descriptor, str(os.getpid()).encode())
        os.close(descriptor)
        try:
            self.started = self.clock()
            self.deadline = self.started + self.budget_seconds
            self.activity = ""
            self.history_audit = None
            self.work = {"checked_at": now.isoformat(), "replays": 0, "reuse": None}
            report = self._run(now)
            if (self.root / "continuity" / "plan.json").exists():
                try:
                    from .refinement_audit import audit
                    # Running with -m creates a distinct __main__ exception class.
                    audit(self, now, pending=bool(report.get("recorded", {}).get("pending_compaction")),
                          budget_error=_BudgetExceeded)
                except Exception as error:
                    logging.getLogger(__name__).warning("[continuity_gap] %s", type(error).__name__)
            (self.root / "error.json").unlink(missing_ok=True)  # an earlier crash no longer describes the pipeline
            return report
        finally:
            lock.unlink(missing_ok=True)

    def _fresh_state(self, old: dict[str, Any], config: BotConfig, label: str) -> dict[str, Any]:
        """Archive `old` and start over, keeping what must outlive any experiment: burned holdouts and the last change."""
        previous = (old.get("candidate") or {}).get("version", "unselected")
        _archive_report(self.root, f"{previous}-{label}", old)
        return {"version": 1, "experiments": list(old.get("experiments", [])),
                "prior_holdout_end": old.get("tested_through") or old.get("prior_holdout_end"),
                "last_change_day": old.get("last_change_day"), "ranking_since": old.get("ranking_since")}

    def _run(self, now: datetime) -> dict[str, Any]:
        config = _config_from(read_json(self.root / "baseline.json"))
        config = research_strategy(config)
        state = read_json(self.root / "state.json")
        if not isinstance(state, dict):
            state = {"version": 1, "experiments": []}
        elif state.get("execution_rules") != EXECUTION_RULES or state.get("fixed_fingerprint") != fixed_fingerprint(config):
            state = self._fresh_state(state, config, "previous-rules")
        state["execution_rules"] = EXECUTION_RULES
        state["fixed_fingerprint"] = fixed_fingerprint(config)
        state.pop("reason", None)
        try:
            policy = read_json(self.root / "policy.json")
        except ValueError:
            policy = None
        if policy != POLICY:
            return self.save(state, "blocked_policy", reason="approved execution bounds/gates do not match")
        # A running experiment finishes in its own tier; otherwise a ready history bundle wins and the bot's
        # own recordings are the fallback.
        in_flight = bool(state.get("candidate")) and state.get("stage") not in TERMINAL_STAGES
        flight = (state.get("tier") or "history") if in_flight else None
        history_dir = self.root / "history"
        history: dict[str, Any] = {"status": "not_supplied"}
        audit = steps = None
        if flight == "recorded":
            if history_dir.is_dir():
                history = {"status": "not_checked", "reason": "a recorded-tier experiment is in flight"}
        elif flight == "history" or history_dir.is_dir():
            try:
                audit, steps = audit_dataset(history_dir, now, config, refresh_features=True)
                history = {"status": "ready" if audit["ready"] else "not_ready", "reasons": list(audit.get("reasons") or [])[:8]}
            except (OSError, ValueError, KeyError, TypeError) as error:
                if flight == "history":
                    raise
                history = {"status": "error", "error": type(error).__name__, "detail": str(error)[:200]}
        # Current joint experiments need the same frozen, day-paired gates regardless of archive size.
        # Older OHLC bundles remain diagnostic; they cannot bypass recorded logger/borrow/seed evidence.
        tier = "history" if not config.timed_trailing_mode and (flight == "history" or (audit is not None and audit["ready"])) else "recorded"
        if config.timed_trailing_mode and history.get("status") == "ready":
            history = {**history, "promotion_scope": "joint experiments use observed recorded sessions, not bar proxies"}
        before = state.get("tier") or ("history" if "audit" in state or "candidate" in state else None)
        if before not in (None, tier):
            state = self._fresh_state(state, config, f"{before}-tier")
            state["execution_rules"] = EXECUTION_RULES
            state["fixed_fingerprint"] = fixed_fingerprint(config)
        state["tier"] = tier
        if tier == "history":
            return self._run_history(state, config, now, audit, steps)
        self.history_audit = audit
        return self._run_recorded(state, config, now, history)

    def _run_recorded(self, state: dict[str, Any], config: BotConfig, now: datetime, history: dict[str, Any]) -> dict[str, Any]:
        from .recorded_research import run_recorded

        self.work.update(cache_hits=0, skipped=0, budget_seconds=self.budget_seconds)
        try:
            return run_recorded(self, state, config, now, history)
        except _BudgetExceeded:
            return self.save(state, "blocked_replay_budget",
                             reason=f"stopped after the {self.budget_seconds:g}s run budget while {self.activity or 'replaying'}; every "
                                    "finished replay is cached and the next hourly run continues",
                             progress={**(state.get("progress") or {}), "next": "continues on the next hourly run"})

    def _run_history(self, state: dict[str, Any], config: BotConfig, now: datetime, audit: dict[str, Any],
                     steps: list[dict[str, Any]]) -> dict[str, Any]:
        state["audit"] = audit
        if not audit["ready"]:
            return self.save(state, "blocked_data")
        selected = state.get("candidate")
        if selected and selected["dataset_fingerprint"] != audit["fingerprint"]:
            terminal = state.get("stage", state["status"]) in TERMINAL_STAGES
            if not terminal or audit["dataset_id"] in state["experiments"] or not state.get("tested_through") or audit["last_day"] <= state["tested_through"]:
                return self.save(state, "blocked_dataset_changed", reason="freeze dataset through holdout/shadow validation; new experiments need new holdout data")
            write_json(self.root / "reports" / f"{selected['version']}.json", state)
            previous_holdout = state["tested_through"]
            config = research_strategy(_config_from(read_json(self.root / "active-baseline.json"), config))
            write_json(self.root / "baseline.json", asdict(config))
            state = {"version": 1, "experiments": state["experiments"], "audit": audit, "prior_holdout_end": previous_holdout,
                     "execution_rules": EXECUTION_RULES, "fixed_fingerprint": fixed_fingerprint(config), "tier": "history",
                     "last_change_day": state.get("last_change_day")}
            selected = None
        elif selected and state["status"].startswith("blocked_") and state.get("stage"):
            state["status"] = state["stage"]
        if selected is None:
            if audit["dataset_id"] in state["experiments"]:
                return self.save(state, "blocked_repeated_holdout")
            training_key = [audit["fingerprint"], state["fixed_fingerprint"], {k: getattr(config, k) for k in BOUNDS},
                            state.get("prior_holdout_end"), MINIMUMS["training"]]
            if state.get("training_no_match_key") == training_key:
                self.work["reuse"] = "unchanged_training_no_match"
                return self.save(state, "no_supported_refinement")
            state.pop("training_no_match_key", None)
            days = _entry_days(steps, config)
            holdout_day = days[int(len(days) * 0.8)]
            if state.get("prior_holdout_end"):
                fresh = [day for day in days if day.isoformat() > state["prior_holdout_end"]]
                if not fresh:
                    return self.save(state, "blocked_new_holdout")
                holdout_day = fresh[0]
            development = [step for step in steps if _day(step) < holdout_day.isoformat()]
            development_days = _entry_days(development, config)
            if len(development_days) < 2:
                return self.save(state, "blocked_data", reason="insufficient regular-session development dates")
            validation_start = development_days[int(len(development_days) * 0.6)]
            training = [step for step in development if _day(step) < validation_start.isoformat()]
            state["benchmark"] = self.evaluate(steps, config)
            baseline_training = self.evaluate(training, config)
            candidates = []
            search = {"tested": 0, "improved_net_pnl": 0, "with_minimum_trades": 0, "with_replay_errors": 0}
            grid = execution_grid(config)
            # No candidate can repair a failed baseline evidence gate. A negative baseline P&L,
            # however, does not disqualify an improving, profitable candidate.
            blockers = [key for key in ("errors", "open_exposure", "missing_signals") if baseline_training.get(key)]
            if baseline_training["trades"] < MINIMUMS["training"]:
                blockers.append("insufficient_baseline_trades")
            for name, values in (() if blockers else grid):
                for value in values:
                    parameters = {key: getattr(config, key) for key in BOUNDS}
                    parameters[name] = value
                    if parameters == {key: getattr(config, key) for key in BOUNDS}:
                        continue
                    result = self.evaluate(training, replace(config, **parameters))
                    search["tested"] += 1
                    search["improved_net_pnl"] += int(result["net_pnl"] > baseline_training["net_pnl"])
                    search["with_minimum_trades"] += int(result["trades"] >= MINIMUMS["training"])
                    search["with_replay_errors"] += int(result["errors"] != 0)
                    if acceptable(baseline_training, result, MINIMUMS["training"]):
                        candidates.append((result["net_pnl"], parameters, result))
            state["baseline_training"] = baseline_training
            state["training_search"] = {**search, "baseline_blockers": blockers}
            if not candidates:
                if not (search["with_replay_errors"] or baseline_training["errors"] or state["benchmark"]["errors"]):
                    state["training_no_match_key"] = training_key
                return self.save(state, "no_supported_refinement")
            _, parameters, training_result = max(candidates, key=lambda item: item[0])
            selected = {"parameters": parameters, "selected_at": now.isoformat(), "dataset_fingerprint": audit["fingerprint"],
                        "version": _candidate_version(parameters, audit["fingerprint"], fixed_fingerprint(config)),
                        "training": training_result, "holdout_start": str(holdout_day), "validation_start": str(validation_start)}
            state["candidate"] = selected
            state["tested_through"] = audit["last_day"]
            self.save(state, "validating_walk_forward")
        if state["status"] in ("validating_walk_forward", "validating_holdout", "validating_stress"):
            if not self.validate_candidate(state, steps, config):
                return state
        if state["status"] not in ("awaiting_forward_shadow", "promoted"):
            return self.save(state, state["status"])
        feedback = read_json(self.root / "rollback.json", {})
        if feedback.get("version") == selected["version"]:
            return self.save(state, "rolled_back", rollback=feedback)
        if state["status"] == "promoted":
            return self.save(state, state["status"])
        forward = merge_steps(sorted(self.live_data.glob("*.jsonl")), now=now)
        forward = [step for step in forward if datetime.fromisoformat(step["time"]) > datetime.fromisoformat(selected["selected_at"])]
        if not forward:
            state.pop("shadow_no_match_key", None)
            return self.save(state, "awaiting_forward_shadow", shadow={"paired_trades": 0, "reason": "no post-selection observations"})
        # Hash the actual merged observations, not the latest timestamp/file size: corrections count too.
        digest = hashlib.sha256()
        for step in forward:
            digest.update(json.dumps(step, sort_keys=True, allow_nan=False).encode() + b"\n")
        shadow_key = [selected["version"], digest.hexdigest(), {k: getattr(config, k) for k in BOUNDS}, MINIMUMS["shadow"]]
        if state.get("shadow_no_match_key") == shadow_key:
            self.work["reuse"] = "unchanged_forward_shadow"
            return self.save(state, "awaiting_forward_shadow")
        state.pop("shadow_no_match_key", None)
        base = self.evaluate(forward, config)
        candidate = self.evaluate(forward, replace(config, **selected["parameters"]))
        paired = len(set(base.get("trade_keys", [])) & set(candidate.get("trade_keys", [])))
        state["shadow"] = {"baseline": base, "candidate": candidate, "paired_trades": paired}
        if paired < MINIMUMS["shadow"] or not acceptable(base, candidate, MINIMUMS["shadow"]):
            state["shadow"]["reason"] = ("insufficient paired post-selection trades" if paired < MINIMUMS["shadow"]
                                         else "paired execution or performance gates not met")
            if not (base["errors"] or candidate["errors"]):
                state["shadow_no_match_key"] = shadow_key
            return self.save(state, "awaiting_forward_shadow")
        promotion = {"version": selected["version"], "parameters": selected["parameters"], "previous": {key: getattr(config, key) for key in BOUNDS},
                     "promoted_at": now.isoformat(), "policy": POLICY, "fixed_fingerprint": fixed_fingerprint(config),
                     "training": {"baseline": state["baseline_training"], "candidate": selected["training"]},
                     "evidence": {name: state[name] for name in ("audit", "walk_forward", "holdout", "stress", "shadow")}}
        write_json(self.root / "promotion.json", promotion)
        return self.save(state, "promoted")

    def validate_candidate(self, state: dict[str, Any], steps: list[dict[str, Any]], config: BotConfig) -> bool:
        selected = state["candidate"]
        candidate_config = replace(config, **selected["parameters"])
        validation_steps = [step for step in steps if selected["validation_start"] <= _day(step) < selected["holdout_start"]]
        validation_days = _entry_days(validation_steps, config)
        state.setdefault("walk_forward", [])
        for index in range(len(state["walk_forward"]), 3):
            start = validation_days[index * len(validation_days) // 3].isoformat()
            end = selected["holdout_start"] if index == 2 else validation_days[(index + 1) * len(validation_days) // 3].isoformat()
            fold = [step for step in validation_steps if start <= _day(step) < end]
            base = self.evaluate(fold, config)
            candidate = self.evaluate(fold, candidate_config)
            state["walk_forward"].append({"baseline": base, "candidate": candidate})
            if not acceptable(base, candidate, MINIMUMS["validation"]):
                state["experiments"].append(state["audit"]["dataset_id"])
                self.save(state, "rejected_validation")
                return False
            self.save(state, "validating_walk_forward")
        holdout = [step for step in steps if _day(step) >= selected["holdout_start"]]
        self.save(state, "validating_holdout")
        if "holdout" not in state:
            state["tested_through"] = max(_day(step) for step in holdout)
            state["experiments"].append(state["audit"]["dataset_id"])
            state["holdout"] = {"baseline": self.evaluate(holdout, config), "candidate": self.evaluate(holdout, candidate_config)}
            self.save(state, "validating_holdout")
        if not acceptable(state["holdout"]["baseline"], state["holdout"]["candidate"], MINIMUMS["holdout"]):
            self.save(state, "rejected_holdout")
            return False
        state.setdefault("stress", [])
        for scenario in STRESS_SCENARIOS[len(state["stress"]):]:
            base = self.evaluate(holdout, config, scenario)
            candidate = self.evaluate(holdout, candidate_config, scenario)
            state["stress"].append({"scenario": asdict(scenario), "baseline": base, "candidate": candidate})
            if not acceptable(base, candidate, 1, improvement=False):
                self.save(state, "rejected_stress")
                return False
            self.save(state, "validating_stress")
        self.save(state, "awaiting_forward_shadow")
        return True


def valid_promotion(promotion: Any) -> bool:
    try:
        if not isinstance(promotion, dict) or promotion["policy"] != POLICY or not valid_parameters(promotion["parameters"]) or not valid_parameters(promotion["previous"]):
            return False
        evidence = promotion["evidence"]
        audit = evidence["audit"]
        if not isinstance(audit, dict):
            return False
        if "recorded" in (audit.get("tier"), audit.get("coverage_mode")) or audit.get("source") == "bot-recorder":
            from .recorded_research import valid_recorded_promotion
            return valid_recorded_promotion(promotion)
        if "selection_profile" in promotion["parameters"] or "selection_profile" in promotion["previous"]:
            return False  # joint promotions need recorded labels, paired shadow and directional evidence
        minimum_days = 90 if audit.get("coverage_mode") == "maximum_available" else 1000
        if audit["ready"] is not True or audit["trading_days"] < minimum_days or audit.get("coverage_sufficient", minimum_days == 1000) is not True:
            return False
        selection_counts = audit.get("selection_signal_observations", {})
        if not all(type(selection_counts.get(name)) is int and selection_counts[name] > 0
                   for name in ("same_time_relative_volume", "market_relative_strength")):
            return False
        expected = _candidate_version(promotion["parameters"], audit["fingerprint"], promotion["fixed_fingerprint"])
        if promotion["version"] != expected or not acceptable(**promotion["training"], minimum=MINIMUMS["training"]):
            return False
        if len(evidence["walk_forward"]) != 3 or not all(acceptable(**fold, minimum=MINIMUMS["validation"]) for fold in evidence["walk_forward"]):
            return False
        if not acceptable(**evidence["holdout"], minimum=MINIMUMS["holdout"]):
            return False
        if (len(evidence["stress"]) != len(STRESS_SCENARIOS)
                or not all(item.get("scenario") == asdict(scenario) and acceptable(item["baseline"], item["candidate"], 1, improvement=False)
                           for item, scenario in zip(evidence["stress"], STRESS_SCENARIOS))):
            return False
        shadow = evidence["shadow"]
        actual_pairs = len(set(shadow["baseline"].get("trade_keys", [])) & set(shadow["candidate"].get("trade_keys", [])))
        if actual_pairs < MINIMUMS["shadow"] or shadow["paired_trades"] != actual_pairs or not acceptable(shadow["baseline"], shadow["candidate"], MINIMUMS["shadow"]):
            return False
        return math.isfinite(float(shadow["baseline"]["closed_drawdown"]))
    except (KeyError, TypeError, ValueError):
        return False


class ResearchWorker:
    def __init__(self, root: Path, data: Path, log_dir: Path | None = None) -> None:
        self.root = root
        self.data = data
        self.log_dir = log_dir or root
        self.process = None
        self.watchdog = WorkerWatchdog("hourly research", 3600)
        self.next_launch = 0.0

    def tick(self, config: BotConfig) -> None:
        import subprocess
        import sys
        import time

        clock = time.monotonic()
        if self.watchdog.busy(self.process, clock):
            return
        if self.process is not None:
            if getattr(self.process, "returncode", 0):
                logging.getLogger("god_help_tradebot").warning(
                    "[research_wait] hourly worker exited %d", self.process.returncode)
            self.process = None
        if clock < self.next_launch:
            return
        self.next_launch = clock + 60  # Startup failure should not lose the entire hour.
        config = regular_session_strategy(config)
        pipeline = ResearchPipeline(self.root, self.data)
        pipeline.initialize(config)
        write_json(self.root / "active-baseline.json", asdict(config))
        environment = {key: value for key, value in os.environ.items() if key.upper() in
                       ("PATH", "PYTHONPATH", "SYSTEMROOT", "WINDIR", "HOME", "LANG", "LC_ALL", "TMP", "TEMP")}
        from .repair_evidence import worker_environment
        environment.update(worker_environment(self, clock))
        with (self.root / "worker.log").open("a", encoding="utf-8") as output:
            self.process = subprocess.Popen([sys.executable, "-m", "god_help_tradebot.research", "--root", str(self.root), "--data", str(self.data),
                                             "--log-dir", str(self.log_dir), "--worker-summary"],
                                            stdin=subprocess.DEVNULL, stdout=output, stderr=output, env=environment)
        self.watchdog.started(clock)
        self.next_launch = clock + 3600

    def close(self) -> None:
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except Exception:
                self.process.kill()
                self.process.wait()
        lock = self.root / ".worker-lock"
        if self.process is not None and lock.exists() and lock.read_text() == str(self.process.pid):
            lock.unlink(missing_ok=True)


def lab_parameters(findings: Any) -> dict[str, float] | None:
    """The strategy lab's published parameters, or None unless the whole file is current and well formed."""
    if not (isinstance(findings, dict) and findings.get("version") == LAB_FINDINGS_VERSION
            and findings.get("strategy_epoch") == STRATEGY_EPOCH and isinstance(findings.get("parameters"), dict)):
        return None
    parameters = findings["parameters"]
    if not set(parameters) <= set(LAB_PARAMETERS):
        return None
    for key, value in parameters.items():
        if type(value) not in (int, float) or not math.isfinite(value) or not LAB_BOUNDS[key][0] <= value <= LAB_BOUNDS[key][1]:
            return None
    return {key: float(value) for key, value in parameters.items()}


def _retain_predecessor(refinements, active):
    """Retain the chain by reference, avoiding recursive JSON after many successful trials."""
    snapshot = {key: value for key, value in active.items() if key not in ("prior_active", "monitor")}
    if active.get("prior_active"):
        snapshot["prior_version"] = active["prior_active"]["version"]
    refinements.setdefault("confirmed_versions", {})[active["version"]] = snapshot
    return snapshot


def _confirmed_predecessor(active: dict[str, Any], refinements=None) -> dict[str, Any] | None:
    """The confirmed refinement a rolled-back one replaced, when it still describes the settings being restored."""
    prior = active.get("prior_active")
    if (isinstance(prior, dict) and valid_parameters(prior.get("parameters")) and valid_parameters(prior.get("previous"))
            and prior["parameters"] == active["previous"]):
        # Reinstatement starts a new forward-only trial. Never pool observations
        # from the time a different configuration was trading.
        restored = {key: value for key, value in prior.items() if key != "monitor"}
        if restored.get("prior_version") and refinements is not None:
            older = refinements["confirmed_versions"][restored["prior_version"]]
            if (older["parameters"] != restored["previous"] or not older.get("confirmed")
                    or older["version"] in refinements["rejected"]):
                raise ValueError("mismatched retained predecessor")
            restored["prior_active"] = older
        return restored
    return None


class ExecutionController:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._mover_sync_at: float | None = None
        self._mover_report_at: str | None = None
        self._lab_sync_at: float | None = None
        self._lab_report_at: str | None = None
        # The configured value of every setting the lab has changed, so a withdrawn publication restores it.
        self._lab_defaults: dict[str, float] = {}
        self._continuity_at = 0.
        self._continuity_version = None

    def configured_baseline(self, loop: Any) -> BotConfig:
        """The configured settings without anything the lab applied: research always judges candidates against these."""
        return replace(loop._base_config, **self._lab_defaults) if self._lab_defaults else loop._base_config

    def sync_lab_findings(self, loop: Any, summary: Any = None, *, force: bool = False) -> None:
        """Adopt the exit settings the strategy lab published (its own gates already passed), only while flat.

        `force` (startup) skips the throttle and the flat check, because nothing has traded yet. A missing,
        stale or malformed findings file changes nothing. A current file that no longer publishes a setting
        returns it to the configured value, so the lab can withdraw a setting as well as set one.
        """
        import time

        from .monitor import LoopEvent

        clock = time.monotonic()
        if not force and self._lab_sync_at is not None and clock - self._lab_sync_at < 600:
            return
        self._lab_sync_at = clock
        ledger = loop.performance_store
        if ledger is None or not loop.config.daily_peak_mode:
            return
        findings = read_json(self.root / "lab-findings.json")
        parameters = lab_parameters(findings)
        if parameters is None:
            return
        if loop.config.timed_trailing_mode and parameters:
            raise ValueError("the fixed 10:00 / 1% policy cannot accept peak-lab settings")
        events = []
        generated = str(findings.get("checked_at"))
        if summary is not None and generated != self._lab_report_at:
            self._lab_report_at = generated
            events.append(LoopEvent("strategy_lab_report", "account", str(findings.get("summary") or f"strategy lab ran at {generated}")))
        wanted = {key: self._lab_defaults[key] for key in self._lab_defaults if key not in parameters}
        wanted.update(parameters)
        changed = {key: value for key, value in wanted.items() if getattr(loop._base_config, key) != value}
        flat = not (loop.exit_plans or loop._pending_limit or loop._pending_exits or ledger.data.get("active")
                    or ledger.data.get("orders") or ledger.data.get("allocation"))
        if changed and (force or flat):
            before = {key: getattr(loop._base_config, key) for key in changed}
            for key in changed:
                self._lab_defaults.setdefault(key, before[key])
            loop._base_config = replace(loop._base_config, **changed)
            loop.config = ledger.effective_config(loop._base_config)
            for key in list(self._lab_defaults):
                if getattr(loop._base_config, key) == self._lab_defaults[key]:
                    del self._lab_defaults[key]
            evidence = findings.get("evidence") if isinstance(findings.get("evidence"), dict) else {}
            events.append(LoopEvent(
                "strategy_lab_applied", "account",
                "applied while flat: " + ", ".join(f"{key} {before[key]:g} -> {value:g}" for key, value in changed.items())
                + f"; peak hit rate {evidence.get('baseline_hit_rate')}% -> {evidence.get('hit_rate')}%"
                  f", mean return {evidence.get('baseline_mean_return')}% -> {evidence.get('mean_return')}%"
                  f" over {evidence.get('samples')} samples on {evidence.get('days')} days"))
        if summary is not None:
            summary.events.extend(events)

    def sync_top_mover_floor(self, loop: Any, summary: Any) -> None:
        """Report in-sample board-level suggestions without applying them to live selection."""
        import time

        from .monitor import LoopEvent
        from .topmovers import STUDY_VERSION, study_fingerprint

        clock = time.monotonic()
        if self._mover_sync_at is not None and clock - self._mover_sync_at < 600:
            return
        self._mover_sync_at = clock
        if loop.performance_store is None or not loop.config.daily_peak_mode:
            return
        study = read_json(self.root / "top-mover-study.json")
        config = getattr(loop, "_base_config", loop.config)
        recommended = (study.get("recommended") if isinstance(study, dict) and study.get("version") == STUDY_VERSION
                       and study.get("fingerprint") == study_fingerprint(config) else None)
        if not isinstance(recommended, dict) or not study.get("generated_at") or study["generated_at"] == self._mover_report_at:
            return
        best = next((item for item in study.get("combos", []) if isinstance(item, dict)
                     and item.get("list_level") == recommended.get("list") and item.get("top3_level") == recommended.get("top3")), {})
        for kind in ("list", "top3"):
            level = recommended.get(kind)
            if type(level) is not int or not 0 <= level <= 4:
                continue
            summary.events.append(LoopEvent(
                "top_mover_study_advisory" if kind == "list" else "top3_mover_study_advisory", "account",
                f"in-sample {kind} suggestion {level}/4; no holdout or live level change; "
                f"top3_rate={best.get('top3_rate')} vs level-0 {(study.get('baseline') or {}).get('top3_rate')} "
                f"over {best.get('days_with_picks')} days",
            ))
        self._mover_report_at = study["generated_at"]

    def restore(self, loop: Any) -> None:
        self._restore_refinements(loop)
        try:
            self.sync_lab_findings(loop, force=True)
        except (OSError, ValueError) as error:
            import logging
            logging.getLogger(__name__).warning("[strategy_lab_unavailable] %s", type(error).__name__)

    def _restore_refinements(self, loop: Any) -> None:
        refinements = loop.performance_store.data["execution_refinements"]
        active = refinements["active"]
        if active is not None:
            if active.get("fixed_fingerprint") != fixed_fingerprint(loop._base_config):
                refinements["history"].append({"action": "obsolete_strategy", "version": active["version"], "at": loop._now().isoformat()})
                refinements["active"] = None
                loop.performance_store.save()
                return
            if not compatible_parameters(loop._base_config, active["parameters"]):
                raise ValueError("invalid persisted execution refinement")
            loop._base_config = replace(loop._base_config, **active["parameters"])
            loop.config = loop.performance_store.effective_config(loop._base_config)

    def tick(self, loop: Any, summary: Any) -> None:
        from .monitor import LoopEvent

        ledger = loop.performance_store
        if ledger is None:
            return
        refinements = ledger.data["execution_refinements"]
        if ledger.data["paused"] or ledger.data.get("submission_uncertain") or ledger.data["active"] or ledger.data["orders"] or ledger.data.get("allocation") or loop._pending_limit or loop._pending_exits:
            return
        active = refinements["active"]
        if active is not None and not active.get("confirmed"):
            # A recorded-tier promotion is on probation for its first trades and then confirmed, so a later,
            # separately validated one may follow; a history-tier promotion is watched over a rolling window.
            size = active.get("rollback_trades")
            size = size if type(size) is int and 1 <= size <= MINIMUMS["shadow"] else MINIMUMS["shadow"]
            trades = ledger.data["trades"][active["through_trade"]:]
            if len(trades) >= size:
                equity = peak = 1.0
                drawdown = 0.0
                net = 0.0
                # If either tier needs more time, every intervening loss still counts.
                observed = trades if "selection_profile" in active["parameters"] else (
                    trades[:size] if active.get("probation") else trades[-size:])
                for trade in observed:
                    pnl = float(net_pnl(trade))
                    net += pnl
                    equity *= 1 + pnl / float(trade["entry_notional"])
                    peak = max(peak, equity)
                    drawdown = max(drawdown, (peak - equity) / peak)
                logger_failed = False
                logger_pending = False
                if "selection_profile" in active["parameters"]:
                    from .logger_evidence import (fallback_passed, live_logger_evidence, logger_targets,
                                                   realized_target, valid_evidence)
                    evidence = live_logger_evidence(trades, (ledger.data.get("top_movers") or {}).get("results", {}))
                    metrics = evidence["metrics"]
                    fallback = metrics["fallback"]
                    main_pending = evidence["missing_boards"] > 0 or metrics["list"]["samples"] < MIN_MAIN_TRADES
                    logger_pending = main_pending or fallback["samples"] < 5
                    realized_main = any(not trade.get("fallback") and trade.get("exit_notional") is not None
                                        and realized_target(trade) for trade in trades)
                    # A failed completed batch is final even if the other tier is still collecting evidence.
                    logger_failed = (not valid_evidence(evidence)
                                     or any(hits < 4 for hits in metrics["win_rate"]["batch_hits"])
                                     or (fallback["samples"] >= 5 and (not fallback_passed(fallback)
                                                                       or not fallback["realized_targets"]))
                                     or (not main_pending and (not logger_targets(evidence, pool_fallback=True)
                                                               or not realized_main)))
                    # Lack of usable outcomes cannot leave a selection experiment on probation indefinitely.
                    logger_failed = logger_failed or (logger_pending and len(trades) >= 30)
                if net < 0 or drawdown > active["baseline_drawdown"] or logger_failed:
                    prior = _confirmed_predecessor(active, refinements)
                    if any(position.quantity for position in loop.broker.get_positions().values()):
                        return
                    if hasattr(loop.broker, "assert_no_remote_open_orders"):
                        loop.broker.assert_no_remote_open_orders()
                    loop._base_config = replace(loop._base_config, **active["previous"])
                    loop.config = ledger.effective_config(loop._base_config)
                    refinements["rejected"].append(active["version"])
                    refinements["history"].append({"action": "rollback", "version": active["version"], "at": loop._now().isoformat(),
                                                   "net_pnl_after_modeled_fees": net, "closed_drawdown": drawdown,
                                                   "logger_failure": logger_failed})
                    if tier := active.get("ranking_tier"):
                        refinements["history"][-1]["ranking_tier"] = tier
                    refinements["active"] = prior
                    ledger.save()
                    write_json(self.root / "rollback.json", refinements["history"][-1])
                    summary.events.append(LoopEvent("research_rollback", "account", "execution refinement reverted after forward deterioration"))
                elif active.get("probation") and not logger_pending:
                    active["confirmed"] = True
                    ledger.save()
            return
        if loop._base_config.timed_trailing_mode:
            version = active["version"] if active else None
            clock = time.monotonic()
            if clock >= self._continuity_at or self._continuity_version != version:
                self._continuity_at = clock + 60
                self._continuity_version = version
                from .refinement_audit import review
                if review(self.root, loop, summary):
                    return
        if getattr(loop, "_maintenance_block_promotion", False):
            return
        promotion = read_json(self.root / "promotion.json")
        if not isinstance(promotion, dict) or promotion.get("version") in refinements["rejected"]:
            return
        if (active is not None and promotion.get("version") == active.get("version")) or any(
                isinstance(item, dict) and item.get("action") == "promotion" and item.get("version") == promotion.get("version")
                for item in refinements["history"]):
            return
        if (read_json(self.root / "policy.json") != POLICY or not valid_promotion(promotion)
                or not compatible_parameters(loop._base_config, promotion.get("parameters"))
                or promotion.get("fixed_fingerprint") != fixed_fingerprint(loop._base_config)
                or loop._base_config.timed_trailing_mode and
                promotion["evidence"]["audit"].get("entry_policy") != entry_policy(loop._base_config)):
            summary.events.append(LoopEvent("research_promotion_blocked", "account", "approved execution bounds or validation evidence failed"))
            return
        if loop._base_config.timed_trailing_mode:
            before = min(promotion["training"]["baseline"]["by_day"])
            values = promotion["parameters"]
            if getattr(loop, "_opening_pick", None) is not None:
                return  # Do not change rankers between a prepared choice and its opening checks.
            if (not loop._base_config.paper_mode or getattr(loop.broker, "live_mode", False)
                    or not ranking_evidence.authorized(self.root, promotion)
                    or not ranking_policy.bound(self.root, promotion["previous"], values, before)):
                summary.events.append(LoopEvent("research_promotion_blocked", "account",
                                                "paper-only ranking or sealed model evidence unavailable"))
                return
        if any(position.quantity for position in loop.broker.get_positions().values()):
            return
        if hasattr(loop.broker, "assert_no_remote_open_orders"):
            loop.broker.assert_no_remote_open_orders()
        previous = research_parameters(loop._base_config)
        recorded = promotion.get("tier") == "recorded"
        if promotion.get("previous") != previous:
            return  # judged against settings that are no longer the live ones
        refinements["active"] = {"version": promotion["version"], "parameters": promotion["parameters"], "previous": previous,
                                  "fixed_fingerprint": promotion["fixed_fingerprint"],
                                  "through_trade": len(ledger.data["trades"]),
                                  "baseline_drawdown": promotion["rollback_drawdown"] if recorded
                                  else promotion["evidence"]["shadow"]["baseline"]["closed_drawdown"]}
        if recorded:
            refinements["active"].update(rollback_trades=promotion["rollback_trades"], probation=True)
            tier = ranking_policy.change(previous, promotion["parameters"])
            if tier:
                refinements["active"]["ranking_tier"] = tier
            if active is not None:
                refinements["active"]["prior_active"] = _retain_predecessor(refinements, active)
        refinements["history"].append({"action": "promotion", "version": promotion["version"], "at": loop._now().isoformat(),
                                       "parameters": promotion["parameters"], "previous": previous})
        if tier := refinements["active"].get("ranking_tier"):
            refinements["history"][-1]["ranking_tier"] = tier
        ledger.save()
        loop._base_config = replace(loop._base_config, **promotion["parameters"])
        loop.config = ledger.effective_config(loop._base_config)
        summary.events.append(LoopEvent("research_promotion", "account", f"applied approved execution version {promotion['version']} while flat"))
        if (self.root / "continuity" / "plan.json").exists():
            write_json(self.root / "continuity" / "plan.json", None)


def main() -> None:
    parser = argparse.ArgumentParser(description="Isolated, credential-free strategy research")
    parser.add_argument("--root", default="research")
    parser.add_argument("--data", default="data")
    parser.add_argument("--log-dir", default=None, help="directory for strategy_lab.log (default: --root)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--audit", action="store_true")
    mode.add_argument("--worker-summary", action="store_true", help="log one execution research summary instead of the full JSON report")
    mode.add_argument("--export-features", action="store_true",
                      help="prepare reconstructed M5 features for checking an external history bundle (no replay)")
    args = parser.parse_args()
    if hasattr(os, "nice"):
        os.nice(10)
    if os.name == "posix":
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        limit = 384 * 1024 * 1024
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        if soft != resource.RLIM_INFINITY:
            limit = min(limit, soft)
        resource.setrlimit(resource.RLIMIT_AS, (limit, hard))
    pipeline = ResearchPipeline(args.root, args.data)
    from .botconfig import load_bot_config
    config = regular_session_strategy(_config_from(read_json(pipeline.root / "active-baseline.json"), load_bot_config()))
    pipeline.initialize(config)
    companion_errors = {}
    parallel = {}
    if not (args.audit or args.export_features):
        try:
            from .historical_study import refresh
            prices = refresh(pipeline.root / "webull")
            if prices and args.worker_summary:
                print("[historical_prices]", prices["status"], prices["covered"], "of", prices["total"],
                      "tickers processed, promotion_eligible=False", flush=True)
        except Exception as error:
            companion_errors["historical_prices"] = type(error).__name__
        try:
            from .shadow_study import refresh as refresh_shadow
            parallel = refresh_shadow(pipeline.root, pipeline.live_data, datetime.now(EASTERN))
        except Exception as error:
            companion_errors["parallel_research"] = type(error).__name__
        try:
            from .topmovers import run_top_mover_study

            previous = read_json(pipeline.root / "top-mover-study.json")
            study = run_top_mover_study(Path(args.data), config, now=datetime.now(timezone.utc),
                                       cache_path=pipeline.root / "top-mover-study-cache.json")
            if previous is not None and previous.get("fingerprint") != study["fingerprint"]:
                digest = hashlib.sha256(json.dumps(previous, sort_keys=True).encode()).hexdigest()[:16]
                write_json(pipeline.root / "reports" / f"top-mover-{digest}-previous-rules.json", previous)
            write_json(pipeline.root / "top-mover-study.json", study)
        except Exception as error:  # the study never blocks the execution research below
            companion_errors["top_mover"] = type(error).__name__
            write_json(pipeline.root / "top-mover-study-error.json", {"error": type(error).__name__, "detail": str(error)})
    try:
        if args.export_features:
            from .historical_inputs import HistoricalInputArchive
            webull = pipeline.root / "webull"
            archive = HistoricalInputArchive(webull / "inputs" / "archive")
            rows = archive.export_bar_features(webull / "bars", webull / "reconstructed-features.jsonl", now=datetime.now(timezone.utc))
            print(json.dumps({"status": "features_exported", "rows": rows}))
        elif args.audit:
            report, _ = audit_dataset(pipeline.root / "history", datetime.now(timezone.utc), config)
            write_json(pipeline.root / "audit.json", report)
            print(json.dumps(report, indent=2, allow_nan=False))
        else:
            report = pipeline.run()
            try:
                from .strategy_lab import run_strategy_lab

                lab_report = run_strategy_lab(pipeline.root, config, log_dir=args.log_dir or pipeline.root, data_dir=Path(args.data))
            except Exception as error:  # the audit cannot hide the joint pipeline's result
                companion_errors["strategy_lab"] = type(error).__name__
                write_json(pipeline.root / "strategy-lab-error.json", {"error": type(error).__name__, "detail": str(error)})
            audit = report.get("audit", {})
            recorded = report.get("recorded") or {}
            if args.worker_summary:
                from .rolling_reviews import compact
                rolling = recorded.get("baseline_rolling_reviews")
                print("[execution_research]", json.dumps({
                    "status": report["status"], "tier": report.get("tier"), "reason": report.get("reason"),
                    "baseline_rolling_reviews": compact(rolling) if rolling else None,
                    "finalist_research": parallel.get("finalist_research", {}).get("status"),
                    "ranking_inputs": parallel.get("ranking_inputs", {}).get("status"),
                    "adaptive_learning": recorded.get("adaptive_learning"),
                    "signal_learning": {tier: report.get("status") for tier, report in
                                        parallel.get("signal_learning", {}).items() if isinstance(report, dict)},
                    "ranking_tier": report.get("ranking_tier"),
                    "ranking_evidence": report.get("ranking_evidence"),
                    "parallel_research": {key: parallel.get(key) for key in
                                          ("status", "historical_pairs", "tape_status", "promotion_eligible")},
                    "progress": report.get("progress"), "work": report.get("work"),
                    "recorded": {**{key: recorded.get(key) for key in (
                        "completed_days", "eligible_days", "required_eligible_days", "verified_days", "baseline_trades",
                        "trades_per_day", "pending_compaction", "directions", "unverifiable_window", "entry_evidence",
                        "baseline_main_trades", "baseline_main_by_side", "baseline_fallback", "reach_evidence")},
                                 "unverifiable_days": len(recorded.get("unverifiable_days") or {})} if recorded else None,
                    "history_bundle": report.get("history_bundle"),
                    "feature_export": audit.get("feature_export"), "audit_reasons": audit.get("reasons"),
                    "trading_days": audit.get("trading_days", recorded.get("completed_days")),
                    "training_search": report.get("training_search"),
                    "directional_evidence": report.get("directional_evidence"),
                    "fallback_evidence": report.get("fallback_evidence"),
                    "shadow_reason": report.get("shadow", {}).get("reason"), "companion_errors": companion_errors,
                }, allow_nan=False))
                if not companion_errors:
                    from .repair_evidence import worker_done
                    worker_done(pipeline.root, "retry_research", report, lab_report, parallel)
            else:
                print(json.dumps(report, indent=2, allow_nan=False))
    except Exception as error:
        failure = {"status": "error", "checked_at": datetime.now(timezone.utc).isoformat(),
                   "error": type(error).__name__, "detail": str(error), "companion_errors": companion_errors}
        write_json(pipeline.root / "error.json", failure)
        if args.worker_summary:
            print("[execution_research]", json.dumps(failure), flush=True)
        raise


if __name__ == "__main__":
    main()
