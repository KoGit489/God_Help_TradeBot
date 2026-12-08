from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import tempfile
from dataclasses import asdict, replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .backtest import ExecutionStress, _snapshot_from, load_timeline, merge_observations, run_research_backtest
from .config import LEGACY_PEAK_PARAMETERS, STRATEGY_EPOCH, BotConfig, regular_session_strategy
from .execution_evidence import observed_borrow, observed_quote, source_time
from .schedule import EASTERN, order_window_open


BOUNDS = {"max_limit_slippage_percent": (0.1, 0.5), "entry_chase_polls": (1, 4), "exit_chase_polls": (1, 4)}
LAB_FINDINGS_VERSION = 3
MINIMUMS = {"training": 100, "validation": 50, "holdout": 30, "shadow": 30}
EXECUTION_RULES = "regular-close-v2-fresh-fallback-marketable-limit-distinct-stops-v12"
# Every promotion must survive each scenario, including thin books while entries are open.
STRESS_SCENARIOS = (
    ExecutionStress(spread_multiplier=2, slippage_bps=10),
    ExecutionStress(partial_fraction=0.5, reject_every=7),
    ExecutionStress(outage_every=5, disable_borrow=True),
    ExecutionStress(reject_stops=True, slippage_bps=10),
    ExecutionStress(entry_spread_multiplier=3, entry_partial_fraction=0.25, slippage_bps=10),
)
POLICY = {"version": 1, "approved": True, "bounds": {key: list(value) for key, value in BOUNDS.items()},
          "minimum_trades": MINIMUMS, "requires_positive_net_pnl": True, "no_worse_drawdown": True,
          "execution_only": True, "requires_flat_promotion": True}


def write_json(path: Path, payload: Any, *, compact: bool = False) -> None:
    """Atomically write JSON; compact pages keep multi-year bar archives inside the storage budget."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    text = (json.dumps(payload, separators=(",", ":"), allow_nan=False) if compact
            else json.dumps(payload, indent=2, allow_nan=False))
    temporary.write_text(text + "\n", encoding="utf-8")
    temporary.replace(path)


def read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def valid_parameters(parameters: Any) -> bool:
    return isinstance(parameters, dict) and set(parameters) == set(BOUNDS) and all(
        type(value) in (int, float) and math.isfinite(value) and BOUNDS[key][0] <= value <= BOUNDS[key][1]
        and (key == "max_limit_slippage_percent" or type(value) is int) for key, value in parameters.items()
    )


def fixed_fingerprint(config: BotConfig) -> str:
    from .selection_signals import SELECTION_RULES
    fixed = {key: value for key, value in asdict(config).items() if key not in BOUNDS and key not in LEGACY_PEAK_PARAMETERS}
    fixed["execution_rules"] = EXECUTION_RULES
    fixed["selection_rules"] = SELECTION_RULES
    return hashlib.sha256(json.dumps(fixed, sort_keys=True).encode()).hexdigest()


def _candidate_version(parameters: dict[str, Any], dataset: str, fixed: str) -> str:
    identity = [EXECUTION_RULES, fixed, dataset, parameters]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()[:16]


def _entry_days(steps: list[dict[str, Any]]) -> list[date]:
    stamps = (datetime.fromisoformat(step["time"]).astimezone(EASTERN) for step in steps if step.get("snapshots"))
    return sorted({stamp.date() for stamp in stamps if order_window_open(stamp)})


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
    from .selection_signals import SelectionArchive
    selection_archive = SelectionArchive(webull / "bars")
    augmented += selection_archive.overlay(steps)
    if not steps:
        reasons.append("no historical timeline")
    days = _entry_days(steps)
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
    fields = {"capital_flow": "large_flow_ratio", "analysts": "analyst_buy_ratio", "news": "news_article_count", "patterns": "pattern_score", "orderflow": "orderflow_score"}
    executable_quotes = 0
    borrow_observed = 0
    unmatched_quotes = missing_borrow = 0
    for step in steps:
        when = datetime.fromisoformat(step["time"]).astimezone(EASTERN)
        entry_window = order_window_open(when)
        candidates = {s["symbol"] for s in step["snapshots"]}
        for row in step["snapshots"]:
            try:
                snapshot = _snapshot_from(row, when=when)
                for field in selection_counts:
                    selection_counts[field] += int(entry_window and getattr(snapshot, field) is not None)
                if not all(math.isfinite(v) for v in (snapshot.price, snapshot.change_percent, snapshot.day_high,
                                                       snapshot.day_low, snapshot.bid, snapshot.ask)) or snapshot.price <= 0:
                    raise ValueError("invalid candidate price")
            except (KeyError, ValueError, TypeError, OverflowError):
                reasons.append("invalid point-in-time candidate snapshot")
        for symbol in candidates | {q["symbol"] for q in step["quotes"]} | set(step["confirmations"]) | set(step["borrow"]):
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
                executable_quotes += int(entry_window)
                books.add(quote["symbol"])
        if entry_window:
            known_borrow = {symbol for symbol, row in step["borrow"].items() if observed_borrow(row, when) is not None}
            borrow_observed += len(candidates & known_borrow)
            missing_borrow += len(candidates - known_borrow)
            unmatched_quotes += len(candidates - books)
        for symbol, reports in step["confirmations"].items():
            for direction, report in reports.items():
                if not report.get("asof"):
                    reasons.append("historical signal timestamp unavailable")
                    continue
                asof = source_time(report.get("asof"))
                if asof is None or asof > when:
                    reasons.append("future or unverified signal timestamp")
                if (direction not in ("bullish", "bearish") or type(report.get("signals_present")) is not int
                        or report["signals_present"] < 0 or not isinstance(report.get("passed"), bool)
                        or type(report.get("score")) not in (int, float) or not math.isfinite(report["score"])):
                    reasons.append("invalid historical confirmation")
                for group, field in fields.items():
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
            "entry_candidates_without_depth": unmatched_quotes, "borrow_observations": borrow_observed,
            "entry_candidates_without_borrow": missing_borrow, "verified_file_hashes": hashes if hashes == manifest.get("sha256") else {},
            "provenance_scope": "Local hashes and dated source references checked; vendor authenticity and completeness require operator verification.",
            "historical_fields_augmented": augmented, "feature_export": feature_export,
            "coverage_mode": "maximum_available" if maximum_available else "five_years", "coverage_sufficient": coverage_sufficient,
            "fingerprint": fingerprint.hexdigest()}, steps


def acceptable(baseline: dict[str, Any], candidate: dict[str, Any], minimum: int, *, improvement: bool = True) -> bool:
    keys = ("net_pnl", "drawdown", "loss_severity", "on_time_exit_rate", "win_rate")
    if any(not isinstance(result, dict) or any(not math.isfinite(float(result.get(key, float("nan")))) for key in keys)
           or result.get("errors") or result.get("missing_signals") or result.get("open_exposure")
           or result.get("trades", 0) < minimum for result in (baseline, candidate)):
        return False
    return (candidate["net_pnl"] > 0
            and (candidate["net_pnl"] > baseline["net_pnl"] if improvement else candidate["net_pnl"] >= baseline["net_pnl"])
            and candidate["drawdown"] <= baseline["drawdown"] and candidate["loss_severity"] <= baseline["loss_severity"]
            and 0 <= baseline["on_time_exit_rate"] <= candidate["on_time_exit_rate"] <= 1
            and 0 <= baseline["win_rate"] <= candidate["win_rate"] <= 1)


class ResearchPipeline:
    def __init__(self, root: str | Path, live_data: str | Path,
                 evaluator: Callable = run_research_backtest) -> None:
        self.root = Path(root).resolve()
        self.live_data = Path(live_data).resolve()
        if self.root == Path.cwd().resolve() or (self.root / "equity_performance.json").exists():
            raise ValueError("research state must be isolated from the account execution directory")
        self.root.mkdir(parents=True, exist_ok=True)
        self.evaluator = evaluator
        self.work: dict[str, Any] = {}

    def initialize(self, config: BotConfig) -> None:
        if not (self.root / "policy.json").exists():
            write_json(self.root / "policy.json", POLICY)
        config = regular_session_strategy(config)
        previous = read_json(self.root / "baseline.json")
        # Preserve frozen execution knobs, not stale strategy parameters.
        if previous is None or fixed_fingerprint(BotConfig(**previous)) != fixed_fingerprint(config):
            write_json(self.root / "baseline.json", asdict(config))

    def evaluate(self, steps: list[dict[str, Any]], config: BotConfig, stress: ExecutionStress | None = None) -> dict[str, Any]:
        self.work["replays"] = self.work.get("replays", 0) + 1
        with tempfile.TemporaryDirectory(prefix="replay-", dir=self.root) as directory:
            return self.evaluator(steps, config, Path(directory), stress)

    def save(self, state: dict[str, Any], status: str, **details: Any) -> dict[str, Any]:
        if not status.startswith("blocked_"):
            state["stage"] = status
        state.update(status=status, work=self.work, **details)
        write_json(self.root / "state.json", state)
        write_json(self.root / "report.json", state)
        return state

    def run(self, now: datetime | None = None) -> dict[str, Any]:
        now = now or datetime.now(timezone.utc)
        lock = self.root / ".worker-lock"
        try:
            descriptor = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return {"status": "worker_already_running"}
        os.write(descriptor, str(os.getpid()).encode())
        os.close(descriptor)
        try:
            self.work = {"checked_at": now.isoformat(), "replays": 0, "reuse": None}
            return self._run(now)
        finally:
            lock.unlink(missing_ok=True)

    def _run(self, now: datetime) -> dict[str, Any]:
        config = regular_session_strategy(BotConfig(**read_json(self.root / "baseline.json")))
        state = read_json(self.root / "state.json")
        if state is None:
            state = {"version": 1, "experiments": []}
        elif state.get("execution_rules") != EXECUTION_RULES or state.get("fixed_fingerprint") != fixed_fingerprint(config):
            previous = (state.get("candidate") or {}).get("version", "unselected")
            write_json(self.root / "reports" / f"{previous}-previous-rules.json", state)
            state = {"version": 1, "experiments": state["experiments"],
                     "prior_holdout_end": state.get("tested_through") or state.get("prior_holdout_end")}
        state["execution_rules"] = EXECUTION_RULES
        state["fixed_fingerprint"] = fixed_fingerprint(config)
        state.pop("reason", None)
        if read_json(self.root / "policy.json") != POLICY:
            return self.save(state, "blocked_policy", reason="approved execution bounds/gates do not match")
        audit, steps = audit_dataset(self.root / "history", now, config, refresh_features=True)
        state["audit"] = audit
        if not audit["ready"]:
            return self.save(state, "blocked_data")
        selected = state.get("candidate")
        if selected and selected["dataset_fingerprint"] != audit["fingerprint"]:
            terminal = state.get("stage", state["status"]) in ("promoted", "rolled_back", "rejected_validation", "rejected_holdout", "rejected_stress")
            if not terminal or audit["dataset_id"] in state["experiments"] or not state.get("tested_through") or audit["last_day"] <= state["tested_through"]:
                return self.save(state, "blocked_dataset_changed", reason="freeze dataset through holdout/shadow validation; new experiments need new holdout data")
            write_json(self.root / "reports" / f"{selected['version']}.json", state)
            previous_holdout = state["tested_through"]
            config = regular_session_strategy(BotConfig(**read_json(self.root / "active-baseline.json", asdict(config))))
            write_json(self.root / "baseline.json", asdict(config))
            state = {"version": 1, "experiments": state["experiments"], "audit": audit, "prior_holdout_end": previous_holdout,
                     "execution_rules": EXECUTION_RULES, "fixed_fingerprint": fixed_fingerprint(config)}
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
            days = _entry_days(steps)
            holdout_day = days[int(len(days) * 0.8)]
            if state.get("prior_holdout_end"):
                fresh = [day for day in days if day.isoformat() > state["prior_holdout_end"]]
                if not fresh:
                    return self.save(state, "blocked_new_holdout")
                holdout_day = fresh[0]
            development = [step for step in steps if _day(step) < holdout_day.isoformat()]
            development_days = _entry_days(development)
            if len(development_days) < 2:
                return self.save(state, "blocked_data", reason="insufficient regular-session development dates")
            validation_start = development_days[int(len(development_days) * 0.6)]
            training = [step for step in development if _day(step) < validation_start.isoformat()]
            state["benchmark"] = self.evaluate(steps, config)
            baseline_training = self.evaluate(training, config)
            candidates = []
            search = {"tested": 0, "improved_net_pnl": 0, "with_minimum_trades": 0, "with_replay_errors": 0}
            grid = (("max_limit_slippage_percent", (0.1, 0.3, 0.5)), ("entry_chase_polls", (1, 2, 4)), ("exit_chase_polls", (1, 2, 4)))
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
        validation_days = _entry_days(validation_steps)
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
        self.last_launch = 0.0

    def tick(self, config: BotConfig) -> None:
        import subprocess
        import sys
        import time

        if self.process is not None and self.process.poll() is None:
            return
        clock = time.monotonic()
        if self.last_launch and clock - self.last_launch < 3600:
            return
        self.last_launch = clock
        config = regular_session_strategy(config)
        pipeline = ResearchPipeline(self.root, self.data)
        pipeline.initialize(config)
        write_json(self.root / "active-baseline.json", asdict(config))
        environment = {key: value for key, value in os.environ.items() if key.upper() in
                       ("PATH", "PYTHONPATH", "SYSTEMROOT", "WINDIR", "HOME", "LANG", "LC_ALL", "TMP", "TEMP")}
        with (self.root / "worker.log").open("a", encoding="utf-8") as output:
            self.process = subprocess.Popen([sys.executable, "-m", "god_help_tradebot.research", "--root", str(self.root), "--data", str(self.data),
                                             "--log-dir", str(self.log_dir), "--worker-summary"],
                                            stdin=subprocess.DEVNULL, stdout=output, stderr=output, env=environment)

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
    """The fixed-strategy bar lab is advisory; reject every attempted parameter publication."""
    if not (isinstance(findings, dict) and findings.get("version") == LAB_FINDINGS_VERSION
            and findings.get("strategy_epoch") == STRATEGY_EPOCH and isinstance(findings.get("parameters"), dict)):
        return None
    parameters = findings["parameters"]
    return {} if not parameters else None


class ExecutionController:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._mover_sync_at: float | None = None
        self._lab_sync_at: float | None = None
        self._lab_report_at: str | None = None

    def sync_lab_findings(self, loop: Any, summary: Any = None, *, force: bool = False) -> None:
        """Report a current advisory lab run without changing the live strategy."""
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
        events = []
        generated = str(findings.get("checked_at"))
        if summary is not None and generated != self._lab_report_at:
            self._lab_report_at = generated
            events.append(LoopEvent("strategy_lab_report", "account", str(findings.get("summary") or f"strategy lab ran at {generated}")))
        if summary is not None:
            summary.events.extend(events)

    def sync_top_mover_floor(self, loop: Any, summary: Any) -> None:
        """Raise (never lower) the persistent top-mover floors the research study recommends."""
        import time

        from .monitor import LoopEvent
        from .topmovers import STUDY_VERSION, study_fingerprint

        clock = time.monotonic()
        if self._mover_sync_at is not None and clock - self._mover_sync_at < 600:
            return
        self._mover_sync_at = clock
        ledger = loop.performance_store
        if ledger is None or not loop.config.daily_peak_mode:
            return
        study = read_json(self.root / "top-mover-study.json")
        config = getattr(loop, "_base_config", loop.config)
        recommended = (study.get("recommended") if isinstance(study, dict) and study.get("version") == STUDY_VERSION
                       and study.get("fingerprint") == study_fingerprint(config) else None)
        if not isinstance(recommended, dict):
            return
        best = next((item for item in study.get("combos", []) if isinstance(item, dict)
                     and item.get("list_level") == recommended.get("list") and item.get("top3_level") == recommended.get("top3")), {})
        for kind in ("list", "top3"):
            level = recommended.get(kind)
            if type(level) is not int or not 0 <= level <= 4:
                continue
            before = ledger.top_mover_level(kind)
            if ledger.raise_top_mover_floor(kind, level, loop._now(), f"research top-mover study {study.get('generated_at')}"):
                summary.events.append(LoopEvent(
                    "top_mover_research_floor" if kind == "list" else "top3_mover_research_floor", "account",
                    f"backtest raised the persistent {kind} floor to {level}/4 (effective level {before}->{ledger.top_mover_level(kind)}); "
                    f"backtest top3_rate={best.get('top3_rate')} vs level-0 {(study.get('baseline') or {}).get('top3_rate')} "
                    f"over {best.get('days_with_picks')} days",
                ))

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
            if not valid_parameters(active["parameters"]):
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
        if active is not None:
            trades = ledger.data["trades"][active["through_trade"]:]
            if len(trades) >= MINIMUMS["shadow"]:
                equity = peak = 1.0
                drawdown = 0.0
                net = 0.0
                for trade in trades[-MINIMUMS["shadow"]:]:
                    pnl = float(trade["realized_pnl_usd"]) - 0.005 * (trade["entry_quantity"] + trade["exit_quantity"])
                    net += pnl
                    equity *= 1 + pnl / float(trade["entry_notional"])
                    peak = max(peak, equity)
                    drawdown = max(drawdown, (peak - equity) / peak)
                if net < 0 or drawdown > active["baseline_drawdown"]:
                    if any(position.quantity for position in loop.broker.get_positions().values()):
                        return
                    loop._base_config = replace(loop._base_config, **active["previous"])
                    loop.config = ledger.effective_config(loop._base_config)
                    refinements["rejected"].append(active["version"])
                    refinements["history"].append({"action": "rollback", "version": active["version"], "at": loop._now().isoformat(),
                                                   "net_pnl_after_modeled_fees": net, "closed_drawdown": drawdown})
                    refinements["active"] = None
                    ledger.save()
                    write_json(self.root / "rollback.json", refinements["history"][-1])
                    summary.events.append(LoopEvent("research_rollback", "account", "execution refinement reverted after forward deterioration"))
            return
        promotion = read_json(self.root / "promotion.json")
        if promotion is None or promotion.get("version") in refinements["rejected"]:
            return
        if read_json(self.root / "policy.json") != POLICY or not valid_promotion(promotion) or promotion.get("fixed_fingerprint") != fixed_fingerprint(loop._base_config):
            summary.events.append(LoopEvent("research_promotion_blocked", "account", "approved execution bounds or validation evidence failed"))
            return
        if any(position.quantity for position in loop.broker.get_positions().values()):
            return
        if hasattr(loop.broker, "assert_no_remote_open_orders"):
            loop.broker.assert_no_remote_open_orders()
        previous = {key: getattr(loop._base_config, key) for key in BOUNDS}
        refinements["active"] = {"version": promotion["version"], "parameters": promotion["parameters"], "previous": previous,
                                  "fixed_fingerprint": promotion["fixed_fingerprint"],
                                  "through_trade": len(ledger.data["trades"]), "baseline_drawdown": promotion["evidence"]["shadow"]["baseline"]["closed_drawdown"]}
        refinements["history"].append({"action": "promotion", "version": promotion["version"], "at": loop._now().isoformat(),
                                       "parameters": promotion["parameters"], "previous": previous})
        ledger.save()
        loop._base_config = replace(loop._base_config, **promotion["parameters"])
        loop.config = ledger.effective_config(loop._base_config)
        summary.events.append(LoopEvent("research_promotion", "account", f"applied approved execution version {promotion['version']} while flat"))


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
    config = regular_session_strategy(BotConfig(**read_json(pipeline.root / "active-baseline.json", asdict(load_bot_config()))))
    pipeline.initialize(config)
    companion_errors = {}
    if not (args.audit or args.export_features):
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
            from .strategy_lab import run_strategy_lab

            run_strategy_lab(pipeline.root, config, log_dir=args.log_dir or pipeline.root)
        except Exception as error:  # nor does the strategy lab
            companion_errors["strategy_lab"] = type(error).__name__
            write_json(pipeline.root / "strategy-lab-error.json", {"error": type(error).__name__, "detail": str(error)})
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
            audit = report.get("audit", {})
            if args.worker_summary:
                print("[execution_research]", json.dumps({
                    "status": report["status"], "work": report.get("work"), "reason": report.get("reason"),
                    "feature_export": audit.get("feature_export"), "audit_reasons": audit.get("reasons"),
                    "trading_days": audit.get("trading_days"), "training_search": report.get("training_search"),
                    "shadow_reason": report.get("shadow", {}).get("reason"), "companion_errors": companion_errors,
                }, allow_nan=False))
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