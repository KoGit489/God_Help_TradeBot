"""Recorded-data tier of the execution research pipeline.

The bot's own recorder files are the dataset; missing historical inputs are not reconstructed from bars.
Joint research requires observed borrow for shorts. One experiment freezes a window of
completed recorded days (training, three walk-forward folds, holdout; fingerprinted by file hashes), selects at most
one candidate on the training days, and must then pass every gate below. Days recorded after the
window never touch it: they are the forward shadow and, later, the next experiment's fresh holdout.

Gates (RECORDED_MINIMUMS / RECORDED_GATES in research.py, mirrored in policy.json):
  * the candidate beats the baseline on the training days (net P&L) and is no worse on every walk-forward fold and
    on the holdout, each with the existing `acceptable` criteria, never only in aggregate;
  * it is non-inferior in every STRESS_SCENARIOS entry on the holdout days;
  * effect size: its out-of-sample net P&L gain is at least `min_effect_bps` of the baseline's traded notional;
  * significance: the 95% interval of a seeded paired bootstrap over the out-of-sample days (resampling whole
    days) has a lower bound above zero and more days improved than worsened;
  * a forward shadow over days after the window, decided at the first prefix with enough paired trades;
  * long and short results each hold up across the combined out-of-sample periods, including that shadow;
  * unique fallback trades pass the net win and expectancy tests across those same periods;
  * at least `min_interval_days` recorded days since the previous promotion/rollback.
Everything else ends as "no change". The promotion file carries the evidence, so valid_recorded_promotion can
re-derive every gate from it.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any

from .config import BotConfig
from . import ranking_policy, ranking_evidence
from .decision_trace import reliable
from .backtest import research_strategy
from .target_objective import holds_up, summarize_tier, training_key
from .logger_evidence import MAIN_SIDES, fallback_metrics, fallback_passed, main_by_side
from .recorded_history import combine_days, paired_bootstrap, plan_window, window_fingerprint
from .research import (BOUNDS, EXECUTION_RULES, POLICY, RECORDED_GATES, RECORDED_MINIMUMS, STRESS_SCENARIOS,
                       TERMINAL_STAGES, _archive_report, _candidate_version, _config_from, acceptable,
                       fixed_fingerprint, read_json, valid_parameters, write_json)
from .research import (MIN_MAIN_TRADES, MIN_SIDE_PERIODS, entry_policy, research_parameters, research_variants,
                       target_comparison)
from .schedule import EASTERN

SOURCE = "bot-recorder"
COVERAGE = "recorded"
FOLDS = 3
MIN_BOOTSTRAP_DAYS = 10
DAY_EPSILON = 0.005  # a day counts as improved/worsened only beyond half a cent
GRID = (("max_limit_slippage_percent", (0.1, 0.3, 0.5)), ("entry_chase_polls", (1, 2, 4)), ("exit_chase_polls", (1, 2, 4)))
LONG_ONLY_NOTE = "no borrow availability is recorded, so shorts cannot be validated; replays enter longs only"
NOTES = ("new recordings replay the observed completed minute bars, dated context and news; older days with peak input gaps cannot promote",
         "an exit still working when the recorder stopped is settled once against the last observed book",
         "replays re-execute only the symbols the live bot evaluated at the moments it recorded")


def _knobs(config: BotConfig) -> dict[str, Any]:
    return research_parameters(config)


def paired_count(baseline: dict[str, Any], candidate: dict[str, Any], *, selection: bool) -> int:
    if selection:
        # The policy makes one pick per day. Parallel paths cannot create extra paired days.
        return sum(row["trades"] == 1 and candidate["by_day"].get(day, {}).get("trades") == 1
                   for day, row in baseline["by_day"].items())
    return len(set(baseline.get("trade_keys", [])) & set(candidate.get("trade_keys", [])))


def confirm_peak_forward(root: Any, config: BotConfig, proposal: dict[str, Any],
                         now: datetime, deadline: float) -> dict[str, Any]:
    """Confirm a bar-lab proposal on a fixed, prospective recorded window before live adoption.

    The first 20 eligible days AFTER the proposal was frozen are the only window; a
    failed proposal cannot cherry-pick a later window. Cached replays resume within
    the lab's existing time budget. Missing inputs and truncated price paths veto.
    """
    from .research import ResearchPipeline, _BudgetExceeded
    from .peakstudies import STUDY_RULES

    minimum_days = 20
    pipeline = ResearchPipeline(root, root.parent / "data")
    pipeline.deadline = deadline
    pipeline.work = {"replays": 0, "cache_hits": 0, "skipped": 0}
    pipeline.store.today = now.date()
    available = {item["day"]: item for item in pipeline.store.days()}
    days = [day for day, item in available.items()
            if day > proposal["since"] and item.get("eligible") and item.get("peak_steps", 0) > 0][:minimum_days]
    if "forward_days" in proposal:
        days = proposal["forward_days"]
        if any(day not in available or available[day]["fingerprint"] !=
               proposal.get("forward_fingerprints", {}).get(day) for day in days):
            return {"status": "rejected", "days": days, "rules": STUDY_RULES,
                    "note": "frozen prospective window lost or changed recorded data; no replacement days allowed"}
    elif len(days) == minimum_days:
        proposal["forward_days"] = list(days)
        proposal["forward_fingerprints"] = {day: available[day]["fingerprint"] for day in days}
    result: dict[str, Any] = {"status": "waiting", "rules": STUDY_RULES, "since": proposal["since"],
                              "days": days, "required_days": minimum_days,
                              "note": "prospective, long-only recorded confirmation; no later-window retries"}
    coverage: Counter[str] = Counter()
    for day in days:
        coverage.update(available[day].get("peak_source_polls", {}))
    result["observed_source_polls"] = dict(coverage)
    result["recorded_peak_steps"] = sum(available[day].get("peak_steps", 0) for day in days)
    if len(days) < minimum_days:
        return result
    candidate = replace(config, peak_exit_score=proposal["peak_exit_score"],
                        peak_min_run_percent=proposal["peak_min_run_percent"])
    try:
        base = evaluate(pipeline, days, config)
        trial = evaluate(pipeline, days, candidate, baseline=config)
        result.update(baseline=base, candidate=trial)
        check = significance(proposal["id"], [{"baseline": base, "candidate": trial}])
        result["significance"] = check
        if not acceptable(base, trial, 20) or not check["passed"]:
            result.update(status="rejected", note=failed_gate(base, trial, 20) if not acceptable(base, trial, 20)
                          else "prospective improvement is not statistically robust")
            return result
        folds = []
        for part in (days[:10], days[10:]):
            left, right = evaluate(pipeline, part, config), evaluate(pipeline, part, candidate, baseline=config)
            folds.append({"baseline": left, "candidate": right})
            if not acceptable(left, right, 5, improvement=False):
                result.update(status="rejected", note="prospective half-window regressed", folds=folds)
                return result
        result["folds"] = folds
        stress = []
        for scenario in STRESS_SCENARIOS:
            left, right = evaluate(pipeline, days, config, scenario), evaluate(pipeline, days, candidate, scenario, config)
            stress.append({"scenario": asdict(scenario), "baseline": left, "candidate": right})
            if not acceptable(left, right, 5, improvement=False):
                result.update(status="rejected", note="prospective stress regression", stress=stress)
                return result
        result.update(status="passed", stress=stress)
    except _BudgetExceeded:
        result.update(status="resuming", note="recorded confirmation budget reached; completed replays cached")
    return result


def _since(store: Any, day: str | None) -> int:
    """Completed recorded days strictly after `day` (all of them when `day` is None)."""
    return sum(1 for item in store.days() if day is None or item["day"] > day)


def _stamp_day(text: Any) -> str | None:
    try:
        return datetime.fromisoformat(str(text)).astimezone(EASTERN).date().isoformat()
    except ValueError:
        return None


def _read(path: Any, default: Any = None) -> Any:
    """read_json that treats an unreadable file as absent (a torn write never stops the research)."""
    try:
        return read_json(path, default)
    except (OSError, ValueError):
        return default


def _live_config(root: Any) -> BotConfig | None:
    try:
        payload = _read(root / "active-baseline.json")
        return research_strategy(_config_from(payload)) if isinstance(payload, dict) else None
    except (TypeError, ValueError):
        return None


def _rate(trades: float, days: int, fallback: float = 1.0) -> float:
    return min(2.0, max(0.2, trades / days)) if days and trades else fallback


def _progress(stage: str, have: int, required: int, unit: str, rate: float, next_step: str) -> dict[str, Any]:
    missing = max(0, required - have)
    return {"stage": stage, "have": have, "required": required, "unit": unit, "missing": missing,
            "estimated_days": math.ceil(missing / rate) if missing else 0, "next": next_step}


def _days_text(count: int) -> str:
    return f"{count} more trading day{'' if count == 1 else 's'}"


def failed_gate(baseline: dict[str, Any], candidate: dict[str, Any], minimum: int, *, improvement: bool = True) -> str:
    """The first `acceptable` criterion that fails, in plain words."""
    for name, result in (("baseline", baseline), ("candidate", candidate)):
        if result.get("errors"):
            return f"the {name} replay raised errors"
        if result.get("missing_signals"):
            return f"the {name} replay had missing entry signals"
        if result.get("entry_quote_gaps"):
            return f"the {name} replay lacks an executable book needed to compare entry candidates"
        if result.get("open_exposure"):
            return f"the {name} replay ended with open exposure"
        if result.get("peak_input_gaps"):
            return f"the {name} replay lacks recorded peak inputs"
        if result.get("truncated_peak_replay"):
            return f"the {name} replay needed a later price path than the recorder captured"
        if result.get("exit_quote_gaps") or result.get("truncated_exit_replay"):
            return f"the {name} replay has missing price-path evidence or an unobserved exit"
        if result.get("borrow_gaps") or result.get("review_seed_gaps"):
            return f"the {name} lacks observed borrow decisions or the starting logger review state"
        if result.get("trades", 0) < minimum:
            return f"the {name} made {result.get('trades', 0)} trades (needs {minimum})"
    if candidate["trades"] < baseline["trades"]:
        return f"the candidate filled {candidate['trades']} trades against the baseline's {baseline['trades']}; fills outrank profit"
    if candidate["net_pnl"] <= 0:
        return f"candidate net P&L {candidate['net_pnl']:.2f} is not positive"
    if candidate["net_pnl"] <= baseline["net_pnl"] if improvement else candidate["net_pnl"] < baseline["net_pnl"]:
        return f"candidate net P&L {candidate['net_pnl']:.2f} does not {'beat' if improvement else 'match'} the baseline {baseline['net_pnl']:.2f}"
    for key, label in (("drawdown", "drawdown"), ("loss_severity", "worst-loss severity")):
        if candidate[key] > baseline[key]:
            return f"candidate {label} is worse than the baseline"
    for key, label in (("on_time_exit_rate", "on-time exit rate"), ("win_rate", "win rate")):
        if not baseline[key] <= candidate[key]:
            return f"candidate {label} is lower than the baseline"
    if "logger_evidence" in candidate:
        from .logger_evidence import logger_comparison
        if not logger_comparison(baseline, candidate):
            return ("four loggers require complete boards, five main trades, >=4/5 in every full batch, "
                    "positive fallback net expectancy and no rate regression")
        if not target_comparison(baseline, candidate, improvement=improvement):
            return "main target triggers and realized +30% rates must not fall; same-session exits and realized targets in training and shadow are required"
    return "a metric is not finite"


def significance(version: str, parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Effect size and seeded paired bootstrap over the out-of-sample (walk-forward + holdout) days."""
    differences: list[float] = []
    notional = 0.0
    for part in parts:
        base, candidate = part["baseline"]["by_day"], part["candidate"]["by_day"]
        for day in sorted(base):
            differences.append(float(candidate[day]["net_pnl"]) - float(base[day]["net_pnl"]))
        notional += float(part["baseline"].get("traded_notional", 0.0))
    total = sum(differences)
    effect = 10_000.0 * total / notional if notional > 0 else 0.0
    bootstrap = paired_bootstrap(differences, version, RECORDED_GATES["bootstrap_resamples"])
    improved = sum(value > DAY_EPSILON for value in differences)
    worsened = sum(value < -DAY_EPSILON for value in differences)
    passed = (len(differences) >= MIN_BOOTSTRAP_DAYS and notional > 0 and effect >= RECORDED_GATES["min_effect_bps"]
              and bootstrap["lower"] > 0 and improved > worsened)
    return {"days": len(differences), "net_pnl_improvement": total, "baseline_traded_notional": notional,
            "effect_bps": effect, "required_effect_bps": RECORDED_GATES["min_effect_bps"], "improved_days": improved,
            "worsened_days": worsened, "bootstrap": bootstrap, "passed": passed}


def evaluate(pipeline: Any, days: list[str], config: BotConfig, stress: Any = None, baseline: BotConfig | None = None) -> dict[str, Any]:
    """The per-day replays (cached, streamed one day at a time) combined into one result."""
    if config.timed_trailing_mode:
        return pipeline.replay_window(days, config, stress)
    return combine_days([(day, pipeline.replay_day(day, config, stress, baseline)) for day in days])


def describe(store: Any, summary: dict[str, Any], required: int) -> dict[str, Any]:
    days = store.days()
    drops: Counter[str] = Counter()
    for item in days:
        drops.update(item.get("drops", {}))
    return {"source": SOURCE, "coverage_mode": COVERAGE, "directions": "long_only", "directions_note": LONG_ONLY_NOTE,
            "raw_days": summary["raw_days"], "completed_days": len(days), "partial_days": len(summary["partial_days"]),
            "pending_compaction": len(summary["pending_compaction"]), "compacted_this_run": summary["compacted_now"],
            "eligible_days": summary["eligible_days"], "required_eligible_days": required,
            "first_day": days[0]["day"] if days else None, "last_day": days[-1]["day"] if days else None,
            "drops": dict(drops), "notes": list(NOTES)}


def _begin(old: dict[str, Any], config: BotConfig) -> dict[str, Any]:
    """A clean experiment state that keeps what must outlive an experiment: burned holdouts and the last change."""
    return {"version": 1, "experiments": list(old.get("experiments", [])),
            "prior_holdout_end": old.get("tested_through") or old.get("prior_holdout_end"),
            "last_change_day": old.get("last_change_day"), "ranking_since": old.get("ranking_since"),
            "execution_rules": EXECUTION_RULES,
            "fixed_fingerprint": fixed_fingerprint(config), "tier": "recorded",
            "history_bundle": old.get("history_bundle"), "recorded": old.get("recorded")}


def _finish(pipeline: Any, state: dict[str, Any], status: str, reason: str, progress: dict[str, Any] | None = None) -> dict[str, Any]:
    return pipeline.save(state, status, reason=reason, progress=progress)


def run_recorded(pipeline: Any, state: dict[str, Any], config: BotConfig, now: datetime, history: dict[str, Any]) -> dict[str, Any]:
    store, gates = pipeline.store, RECORDED_GATES
    today = now.astimezone(EASTERN).date()
    selected = state.get("candidate")
    in_flight = bool(selected) and state.get("stage") not in TERMINAL_STAGES
    pipeline.activity = "compacting recorded days"
    window = state.get("window") if isinstance(state.get("window"), dict) else {}
    summary = store.refresh(today, deadline=pipeline.deadline, clock=pipeline.clock,
                            protect=list(window.get("days", {})) if in_flight else [])
    pipeline.prune_cache()
    state.pop("audit", None)
    if pipeline.history_audit is not None:
        state["audit"] = pipeline.history_audit  # a supplied but unready bundle's report stays visible
    state.update(tier="recorded", history_bundle=history)
    recorded = state["recorded"] = describe(store, summary, gates["min_eligible_days"])
    if config.timed_trailing_mode:
        # The release seed and the 180-session ceiling restrict the baseline replay.
        # Older in-band books and borrow decisions are archive coverage only.
        recorded["archive_coverage"] = {
            "completed_days": summary["completed_days"], "eligible_days": summary["band_eligible_days"],
            "first_day": recorded["first_day"], "last_day": recorded["last_day"],
            "entry_evidence": summary["entry_evidence"], "reach_evidence": summary["reach_evidence"],
        }
        recorded.update(summary["replay_window"])
        recorded["entry_policy"] = entry_policy(config)
        recorded["ranking_policy"] = ranking_policy.POLICY
        from .shadow_study import summary as shadow_summary
        from .learning_audit import summary as learning_summary
        active = _live_config(pipeline.root)
        if active is None or fixed_fingerprint(active) != fixed_fingerprint(config):
            active = config
        recorded["current_rankings"] = {t: "ABCDEFGHI"[getattr(active, t + "_ranking")] for t in ranking_policy.TIERS}
        recorded["notes"] = [
            "The first session seeded with the current quality rules starts a new continuous window. "
            "Earlier history remains diagnostic. After that boundary every gap still counts.",
            "Both tiers use directional room and measured acceleration. Main may defer until a later "
            "scan or scheduled fallback. Weighted-average brackets are a separate, non-promotable comparison.",
            "Execution paths separate sampled movement from actual fills. Opening competitors, paper path "
            "diagnostics and prospective blocks in parallel_research are excluded from promotion evidence.",
            "Rankings A-I compete for promotion in separate full-size recorded execution trials. Sealed prior "
            "periods may train estimates. Diagnostic results cannot replace execution, borrow, drawdown, "
            "daily participation or paired prospective evidence.",
            "eligible days have a fresh in-band book matching a candidate in the main or fallback window. "
            "The opening rejection extension permits retries only. Purchases must fit simulated buying power",
            "ranked full-market ordinals in older recordings are not band ranks; unknown ranks stay unknown",
            "continuous replay keeps main +30%/-10% and fallback +4%/-2% brackets across polls. "
            "The closing market exit can consume only the available fresh book depth",
            "missing regular-hours price paths, unresolved exits and overnight carries veto promotion",
            "joint signal blends and exit retry cadence are searched; price band, stops and closing exit are fixed",
            "every full batch in all four loggers needs four wins in training, each fold, holdout, stress and "
            "prospective shadow. Fallback counts wins after fees and requires positive net expectancy",
            "each fallback direction needs five distinct out-of-sample days across at least two periods for "
            "both strategies. Each must meet net win and expectancy targets and avoid regression",
            "the unchanged strategy must reproduce recorded symbol, direction and tier at the same decision. "
            "Historical sessions without separate decision books are diagnostic only",
            "each period needs five main trades, no target rate regression and no missed closes; "
            "training and shadow require a whole-trade +30% gross return",
            "each main direction requires five trades across two or more out-of-sample periods including the "
            "prospective shadow, positive candidate net, one realized +30% and no loss of coverage or hit rates",
            "short attempts need observed historical borrow; missing borrow, confirmation or trend checks veto promotion",
            "replays model fills, not broker acknowledgments; share-limit refusals apply only at the observed decision and side",
        ]
        recorded["directions"] = "long_and_short_with_observed_borrow"
        recorded["directions_note"] = "short attempts require dated borrow evidence; unknown availability blocks promotion"
    pipeline.work["compacted_days"] = summary["compacted_now"]
    feedback = _read(pipeline.root / "rollback.json", {})
    changed = _stamp_day(feedback.get("at")) if isinstance(feedback, dict) else None
    if changed and changed > (state.get("last_change_day") or ""):
        state["last_change_day"] = changed
        if feedback.get("ranking_tier"):
            state["ranking_since"] = changed
    if config.timed_trailing_mode:
        # Report the applied ranking immediately, even during compaction or the
        # post-promotion interval when baseline.json deliberately remains frozen.
        if (selected and state.get("stage") == "promoted" and state.get("ranking_tier")
                and not state.get("applied_at") and _knobs(active) == selected["parameters"]
                and not (isinstance(feedback, dict) and feedback.get("version") == selected["version"])):
            state.update(applied_at=now.isoformat(), last_change_day=today.isoformat(), ranking_since=today.isoformat())
        if state.get("ranking_since"):
            from .recorded_history import replay_days, replay_coverage
            recorded.update(replay_coverage(replay_days(store.days(), state["ranking_since"])))
        from .recorded_history import replay_days
        from .validation_health import detection, readiness
        parallel = shadow_summary(pipeline.root)
        recorded["adaptive_learning"] = learning_summary(parallel, recorded)
        recorded["paper_bracket_research"] = parallel.get("bracket_research", {})
        recorded["detection_study"] = detection(pipeline.root, state)
        check = readiness(replay_days(store.days(), state.get("ranking_since")))
        lab = _read(pipeline.root / "strategy-lab.json", {})
        lab = lab if isinstance(lab, dict) else {}
        replay = lab.get("execution_readiness")
        replay = replay if isinstance(replay, dict) else {}
        if (lab.get("fixed_fingerprint") == fixed_fingerprint(config)
                and replay.get("fingerprint") == check["fingerprint"]
                and replay.get("promotion_eligible") is False):
            check = dict(replay, source="strategy_lab", as_of=lab.get("generated_at"))
        recorded["execution_readiness"] = check
    pending = summary["pending_compaction"]
    if pending:
        done = summary["compacted_now"]
        return _finish(pipeline, state, "blocked_data",
                       f"compacting recorded days: {done} done this run, {len(pending)} still waiting; continues on the next hourly run",
                       _progress("compacting", done, done + len(pending), "days", 1.0, "continues automatically"))
    if in_flight:
        return advance(pipeline, state, config, now, recorded)
    if selected and state.get("stage") == "promoted":
        stopped = _after_promotion(pipeline, state, now, today, feedback)
        if stopped is not None:
            return stopped
    eligible, required = recorded["eligible_days"], gates["min_eligible_days"]
    # A mature archive can still diagnose gaps in a new release's initial sessions.
    # Its old days cannot satisfy the actual window's search requirement in start().
    diagnostic = (config.timed_trailing_mode and recorded["completed_days"]
                  and recorded["archive_coverage"]["eligible_days"] >= required)
    if eligible < required and not diagnostic:
        completed = recorded["completed_days"]
        rate = _rate(eligible, completed, 1.0) if completed else 1.0
        return _finish(pipeline, state, "blocked_data",
                       f"{eligible} of {required} regular-session days with an executable entry quote recorded "
                       f"({completed} completed recorded days found; today's partial file is excluded); "
                       f"about {_days_text(math.ceil((required - eligible) / rate))} before any experiment can start",
                       _progress("collecting_days", eligible, required, "eligible days", rate, "an experiment starts automatically"))
    last_change = state.get("last_change_day")
    waited = _since(store, last_change)
    if last_change and waited < gates["min_interval_days"]:
        return _finish(pipeline, state, "blocked_interval",
                       f"{waited} of {gates['min_interval_days']} recorded days have passed since the last execution change "
                       f"({last_change}); the next experiment starts afterwards",
                       _progress("interval", waited, gates["min_interval_days"], "days", 1.0, "an experiment starts automatically"))
    return start(pipeline, state, config, now, recorded)


def _after_promotion(pipeline: Any, state: dict[str, Any], now: datetime, today: Any, feedback: Any) -> dict[str, Any] | None:
    """A written promotion: report a rollback, note when the bot applied it, withdraw it if it never gets applied."""
    selected, gates = state["candidate"], RECORDED_GATES
    if isinstance(feedback, dict) and feedback.get("version") == selected["version"]:
        return pipeline.save(state, "rolled_back", rollback=feedback, progress=None,
                             reason="the bot rolled the promotion back after its live probation trades underperformed")
    live = _live_config(pipeline.root)
    if live is not None and _knobs(live) == selected["parameters"]:
        if not state.get("applied_at"):
            state["applied_at"] = now.isoformat()
            state["last_change_day"] = today.isoformat()
            if state.get("ranking_tier"):
                state["ranking_since"] = today.isoformat()
        return None
    waited = _since(pipeline.store, state.get("last_change_day"))
    if waited < gates["min_interval_days"]:
        return _finish(pipeline, state, "blocked_promotion_pending",
                       f"promotion {selected['version']} is waiting for the bot to apply it while flat ({waited} of "
                       f"{gates['min_interval_days']} days waited)",
                       _progress("promotion_pending", waited, gates["min_interval_days"], "days", 1.0, "withdrawn if never applied"))
    promotion = _read(pipeline.root / "promotion.json")
    if isinstance(promotion, dict) and promotion.get("version") == selected["version"]:
        _archive_report(pipeline.root, f"{selected['version']}-unapplied-promotion", promotion)
        (pipeline.root / "promotion.json").unlink(missing_ok=True)
    pipeline.save(state, "promotion_unapplied", reason="the promotion was never applied by the bot and was withdrawn", progress=None)
    return None


def start(pipeline: Any, state: dict[str, Any], config: BotConfig, now: datetime, recorded: dict[str, Any]) -> dict[str, Any]:
    store, gates, quotas = pipeline.store, RECORDED_GATES, RECORDED_MINIMUMS
    live = _live_config(pipeline.root)
    if live is not None and fixed_fingerprint(live) == fixed_fingerprint(config) and _knobs(live) != _knobs(config):
        config = replace(config, **_knobs(live))  # a new experiment judges candidates against what the bot runs now
        write_json(pipeline.root / "baseline.json", asdict(config))
    prior = state.get("tested_through") or state.get("prior_holdout_end")
    days = store.days()
    if config.timed_trailing_mode:
        from .recorded_history import replay_days
        days = replay_days(days, state.get("ranking_since"))
        if not days:
            return _finish(pipeline, state, "blocked_data", "waiting for full sessions under the current ranking")
    eligible = [item["day"] for item in days if item["eligible"]]
    fingerprints = {item["day"]: item["fingerprint"] for item in days}
    pipeline.activity = "replaying the baseline over recorded days"
    verified: list[tuple[str, int]] = []
    unverifiable: dict[str, list[str]] = {}
    plan: dict[str, Any] | None = None
    if config.timed_trailing_mode:
        members = [item["day"] for item in days]
        base = evaluate(pipeline, members, config)
        from .validation_health import execution_fit
        recorded["execution_calibration"] = execution_fit(
            pipeline.live_data.parent / "equity_performance.orders.log", base.get("first_entries", {}), members,
            allocations=base.get("allocation_by_day", {}))
        recorded["baseline_main_by_side"] = base.get("main_by_side")
        recorded["baseline_objectives"] = base.get("target_objectives")
        recorded["baseline_rolling_reviews"] = base.get("rolling_reviews")
        recorded["baseline_entry_signals"] = base.get("entry_signals", [])
        recorded["baseline_learning_review"] = base.get("learning_review", {})
        recorded["baseline_bracket_research"] = base.get("bracket_research", {})
        recorded["baseline_quality_review"] = base.get("quality_review", {})
        recorded["baseline_fallback"] = base.get("logger_evidence", {}).get("metrics", {}).get("fallback")
        problems = [key for key in ("errors", "missing_signals", "open_exposure", "entry_quote_gaps", "exit_quote_gaps",
                                    "truncated_exit_replay", "borrow_gaps", "review_seed_gaps") if base.get(key)]
        recorded["decision_audit"] = base.get("decision_audit")
        if not reliable(base, baseline=True):
            problems.append("decision_reproduction")
        if base.get("logger_evidence", {}).get("missing_boards"):
            problems.append("missing_final_boards")
        from .validation_health import readiness
        recorded["execution_readiness"] = readiness(days, base, blockers=problems)
        if problems:
            recorded.update(baseline_trades=base["trades"], unverifiable_window=problems)
            return _finish(pipeline, state, "blocked_price_path",
                           "continuous baseline cannot validate this window: " + ", ".join(problems))
        verified = [(day, int(base["by_day"].get(day, {}).get("trades", 0))) for day in members]
        main_days = {row["day"] for row in base.get("logger_evidence", {}).get("rows", []) if row["main"]}
        recorded["baseline_main_trades"] = len(main_days)
        if recorded["eligible_days"] < gates["min_eligible_days"]:
            recorded["baseline_trades"] = base["trades"]
            have, required = recorded["eligible_days"], gates["min_eligible_days"]
            return _finish(pipeline, state, "blocked_trades",
                           f"{have} of {required} eligible days in the current replay window, "
                           f"{base['trades']} baseline trades. Earlier recordings count only toward archive coverage.",
                           _progress("collecting_days", have, required, "eligible days",
                                     _rate(have, len(members)), "checks baseline coverage before searching"))
        plan = plan_window(verified, quotas, folds=FOLDS, after=prior, max_training_days=gates["max_training_days"],
                           main_days=main_days, min_main=MIN_MAIN_TRADES)
        if config.paper_mode:
            from .learning_audit import training_window
            plan = training_window(plan, verified, main_days, MIN_MAIN_TRADES, recorded.get("adaptive_learning", {}))
        if plan["ok"]:
            boundaries = [plan["training"][-1], *(fold[-1] for fold in plan["folds"]), plan["holdout"][-1]]
            if any(day not in base["flat_days"] for day in boundaries):
                return _finish(pipeline, state, "blocked_window_boundary",
                               "a train/validation/holdout boundary splits an open position; no reset or fabricated exit allowed")
    for day in ([] if config.timed_trailing_mode else reversed(eligible)):
        base = pipeline.replay_day(day, config)
        problems = [key for key in ("errors", "missing_signals", "open_exposure") if base.get(key)]
        if problems:
            unverifiable[day] = problems
            continue
        verified.insert(0, (day, int(base.get("trades", 0))))
        plan = plan_window(verified, quotas, folds=FOLDS, after=prior, max_training_days=gates["max_training_days"])
        if plan["ok"] or (prior and day <= prior and not plan["holdout"]):
            break
    trades = sum(count for _, count in verified)
    recorded.update(verified_days=len(verified), baseline_trades=trades, unverifiable_days=dict(list(unverifiable.items())[:20]),
                    trades_per_day=round(trades / len(verified), 2) if verified else None)
    needed = quotas["training"] + FOLDS * quotas["validation"] + quotas["holdout"]
    rate = _rate(trades, len(verified))
    if plan is None:
        return _finish(pipeline, state, "blocked_data",
                       f"none of the {len(eligible)} eligible recorded days replayed cleanly (see unverifiable_days)",
                       _progress("baseline_replay", 0, needed, "baseline trades", rate, "waits for clean recorded days"))
    if not plan["ok"]:
        if plan.get("missing_main"):
            have = MIN_MAIN_TRADES - plan["missing_main"]
            return _finish(pipeline, state, "blocked_trades",
                           f"{plan['reason']}; waiting for complete main logger batches in all five periods",
                           _progress("collecting_main", have, MIN_MAIN_TRADES, "main trades",
                                     _rate(len(main_days), len(verified)), "rechecks all contiguous periods"))
        if prior and not plan["holdout"]:
            have = plan["trades"]["holdout"]
            state["prior_holdout_end"] = prior
            return _finish(pipeline, state, "blocked_new_holdout",
                           f"the holdout must be days after the previous experiment's holdout (ended {prior}): "
                           f"{have} of {quotas['holdout']} baseline trades so far; about "
                           f"{_days_text(max(1, math.ceil((quotas['holdout'] - have) / rate)))}",
                           _progress("new_holdout", have, quotas["holdout"], "baseline trades", rate, "an experiment starts automatically"))
        return _finish(pipeline, state, "blocked_trades",
                       f"a window needs {needed} baseline trades (training {quotas['training']} + {FOLDS} walk-forward folds x "
                       f"{quotas['validation']} + holdout {quotas['holdout']}); {trades} found on {len(verified)} verified days "
                       f"at {trades / len(verified):.2f}/day; about {_days_text(max(1, math.ceil(plan['missing_trades'] / rate)))}. "
                       f"{plan['reason']}",
                       _progress("baseline_trades", trades, needed, "baseline trades", rate, "an experiment starts automatically"))
    searched = state.get("searched_through")
    if searched and not state.get("candidate") and state.get("searched_knobs") == _knobs(config):
        newer = sum(1 for day, _ in verified if day > searched)
        if newer < gates["search_every_days"]:
            pipeline.work["reuse"] = "unchanged_training_no_match"
            return _finish(pipeline, state, "no_supported_refinement",
                           f"no setting beat the baseline at the last search (through {searched}); the next search needs "
                           f"{gates['search_every_days'] - newer} more verified days",
                           _progress("next_search", newer, gates["search_every_days"], "verified days", 1.0, "searches again automatically"))
    pipeline.activity = "searching joint signal/execution variants on training days"
    training = plan["training"]
    base_train = evaluate(pipeline, training, config)
    baseline_knobs = _knobs(config)
    search = {"tested": 0, "improved_net_pnl": 0, "with_minimum_trades": 0, "with_replay_errors": 0}
    skipped_before = pipeline.work["skipped"]
    candidates = []
    for parameters in research_variants(config):
        result = evaluate(pipeline, training, replace(config, **parameters), baseline=config)
        search["tested"] += 1
        search["improved_net_pnl"] += int(result["net_pnl"] > base_train["net_pnl"])
        search["with_minimum_trades"] += int(result["trades"] >= quotas["training"])
        search["with_replay_errors"] += int(result["errors"] != 0)
        if acceptable(base_train, result, quotas["training"], logger_targets=config.timed_trailing_mode):
            candidates.append((result["net_pnl"], parameters, result))
    # Keep the historical 27-way grid intact. Ranking candidates change one
    # tier only, compete on the same training dates and share the single holdout.
    if config.timed_trailing_mode and config.paper_mode:
        trials = search["ranking_trials"] = {tier: {} for tier in ranking_policy.TIERS}
        search["ranking_tested"] = 0
        for tier, arm, parameters in ranking_policy.variants(pipeline.root, baseline_knobs, min(training)):
            if parameters is None:
                trials[tier][arm] = "waiting_for_prior_evidence"
                continue
            result = evaluate(pipeline, training, replace(config, **parameters), baseline=config)
            search["ranking_tested"] += 1
            part = dict(baseline=base_train, candidate=result)
            passed = (acceptable(base_train, result, quotas["training"], logger_targets=True)
                      and ranking_evidence.training_improved(tier, base_train, result)
                      and ranking_policy.traced(tier, baseline_knobs, parameters, part, required=True))
            trials[tier][arm] = "qualified" if passed else "insufficient_improvement"
            if passed:
                candidates.append((result["net_pnl"], parameters, result))
    search["identical_to_baseline"] = pipeline.work["skipped"] - skipped_before
    # Only now (a spent time budget above leaves the old state untouched) does the new experiment replace it.
    # The replay-budget handler holds this same dict. It must checkpoint the
    # selected candidate and burned holdout if validation stops mid-run.
    fresh = _begin(state, config)
    if state.get("candidate"):
        _archive_report(pipeline.root, str(state["candidate"]["version"]), state)
    state.clear()
    state.update(fresh)
    state.update(recorded=recorded, baseline_training=base_train, training_search=search,
                 searched_through=max(plan["holdout"]), searched_knobs=baseline_knobs)
    if not candidates:
        return _finish(pipeline, state, "no_supported_refinement",
                       f"searched {search['tested'] + search.get('ranking_tested', 0)} bounded variants on {len(training)} training days "
                       f"({base_train['trades']} trades): none beat the baseline on every training gate; the next search needs "
                       f"{gates['search_every_days']} more verified days", None)
    _, parameters, training_result = max(candidates, key=lambda item: (
        training_key(item[2]) if config.timed_trailing_mode else item[0]))
    members = [*training, *(day for fold in plan["folds"] for day in fold), *plan["holdout"]]
    if config.timed_trailing_mode:
        members = [day for day in fingerprints if min(members) <= day <= max(members)]
    hashes = {day: fingerprints[day] for day in members}
    fingerprint = window_fingerprint(hashes)
    window = {"first_day": min(hashes), "last_day": max(hashes), "days": hashes, "fingerprint": fingerprint,
              "dataset_id": f"recorded-{fingerprint[:16]}", "training_days": training, "fold_days": plan["folds"],
              "holdout_days": plan["holdout"], "prior_holdout_end": prior, "trades": plan["trades"]}
    state["window"] = window
    state["candidate"] = {"parameters": parameters, "selected_at": now.isoformat(), "dataset_fingerprint": fingerprint,
                          "version": _candidate_version(parameters, fingerprint, fixed_fingerprint(config)), "training": training_result}
    state["ranking_tier"] = ranking_policy.change(baseline_knobs, parameters)
    if state["ranking_tier"]:
        state["ranking_attempt"] = ranking_evidence.reserve(pipeline.root, state["candidate"]["version"])
        from .validation_health import detection
        recorded["detection_study"] = detection(pipeline.root, state)
    state["tested_through"] = window["last_day"]  # the holdout is burned from selection on
    pipeline.save(state, "validating_walk_forward", reason="candidate selected on the training days; validating", progress=None)
    return advance(pipeline, state, config, now, recorded)


def _frozen_problem(store: Any, window: dict[str, Any], *, continuous: bool) -> str | None:
    known = {item["day"]: item["fingerprint"] for item in store.days()}
    if continuous:
        inserted = next((day for day in known if window["first_day"] <= day <= window["last_day"]
                         and day not in window["days"]), None)
        if inserted is not None:
            return inserted
    return next((day for day, fingerprint in window["days"].items() if known.get(day) != fingerprint), None)


def advance(pipeline: Any, state: dict[str, Any], config: BotConfig, now: datetime, recorded: dict[str, Any]) -> dict[str, Any]:
    selected, window = state["candidate"], state["window"]
    problem = _frozen_problem(pipeline.store, window, continuous=config.timed_trailing_mode)
    if problem:
        _archive_report(pipeline.root, f"{selected['version']}-dataset-changed", state)
        state = _begin(state, config)
        state["recorded"] = recorded
        return _finish(pipeline, state, "blocked_dataset_changed",
                       f"frozen recorded day {problem} changed or disappeared; the experiment was discarded (its holdout stays burned)", None)
    candidate_config = replace(config, **selected["parameters"])
    steps = {"validating_walk_forward": _walk_forward, "validating_holdout": _holdout,
             "validating_significance": _significance_stage, "validating_stress": _stress}
    while state["stage"] in steps:
        if not steps[state["stage"]](pipeline, state, config, candidate_config):
            return state
    return _shadow_stage(pipeline, state, config, candidate_config, now, recorded)


def _reject(pipeline: Any, state: dict[str, Any], status: str, reason: str) -> bool:
    pipeline.save(state, status, reason=reason, progress=None)
    return False


def _walk_forward(pipeline: Any, state: dict[str, Any], config: BotConfig, candidate: BotConfig) -> bool:
    window = state["window"]
    results = state.setdefault("walk_forward", [])
    for index in range(len(results), FOLDS):
        pipeline.activity = f"validating walk-forward fold {index + 1} of {FOLDS}"
        days = window["fold_days"][index]
        base, cand = evaluate(pipeline, days, config), evaluate(pipeline, days, candidate, baseline=config)
        results.append({"baseline": base, "candidate": cand, "days": days})
        if not acceptable(base, cand, RECORDED_MINIMUMS["validation"], improvement=False, logger_targets=config.timed_trailing_mode):
            state["experiments"].append(window["dataset_id"])
            return _reject(pipeline, state, "rejected_validation",
                           f"walk-forward fold {index + 1} of {FOLDS} failed: "
                           + failed_gate(base, cand, RECORDED_MINIMUMS["validation"], improvement=False))
        pipeline.save(state, "validating_walk_forward", reason=f"walk-forward fold {index + 1} of {FOLDS} passed", progress=None)
    pipeline.save(state, "validating_holdout", reason="walk-forward passed; testing the holdout", progress=None)
    return True


def _holdout(pipeline: Any, state: dict[str, Any], config: BotConfig, candidate: BotConfig) -> bool:
    window = state["window"]
    if "holdout" not in state:
        pipeline.activity = "evaluating the holdout"
        days = window["holdout_days"]
        state["holdout"] = {"baseline": evaluate(pipeline, days, config), "candidate": evaluate(pipeline, days, candidate, baseline=config),
                            "days": days}
        state["experiments"].append(window["dataset_id"])
    held = state["holdout"]
    if not acceptable(held["baseline"], held["candidate"], RECORDED_MINIMUMS["holdout"], improvement=False,
                      logger_targets=config.timed_trailing_mode):
        return _reject(pipeline, state, "rejected_holdout",
                       "holdout failed: " + failed_gate(held["baseline"], held["candidate"], RECORDED_MINIMUMS["holdout"], improvement=False))
    if config.timed_trailing_mode:
        fallback = fallback_evidence([*state["walk_forward"], held])
        if any(fallback[arm]["periods"] + 1 < MIN_SIDE_PERIODS for arm in ("baseline", "candidate")):
            return _reject(pipeline, state, "rejected_holdout",
                           "fallback evidence is absent for an entire arm before the prospective shadow")
    pipeline.save(state, "validating_significance", reason="holdout passed; testing effect size and significance", progress=None)
    return True


def _significance_stage(pipeline: Any, state: dict[str, Any], config: BotConfig, candidate: BotConfig) -> bool:
    from .validation_health import clusters
    result = state["significance"] = significance(state["candidate"]["version"], [*state["walk_forward"], state["holdout"]])
    if not result["passed"]:
        bootstrap = result["bootstrap"]
        return _reject(pipeline, state, "rejected_significance",
                       f"not persistent enough: effect {result['effect_bps']:.1f} bps (needs {result['required_effect_bps']:g}), "
                       f"bootstrap lower bound {bootstrap['lower']:.2f} (must be > 0), {result['improved_days']} days improved vs "
                       f"{result['worsened_days']} worsened over {result['days']} out-of-sample days")
    if config.timed_trailing_mode:
        result["weeks"] = clusters([*state["walk_forward"], state["holdout"]], state["candidate"]["version"])
        if not result["weeks"]["passed"]:
            return _reject(pipeline, state, "rejected_significance", "gain not robust across independent market weeks")
    pipeline.save(state, "validating_stress", reason="significance passed; stress testing the holdout days", progress=None)
    return True


def _stress(pipeline: Any, state: dict[str, Any], config: BotConfig, candidate: BotConfig) -> bool:
    days = state["window"]["holdout_days"]
    results = state.setdefault("stress", [])
    for index in range(len(results), len(STRESS_SCENARIOS)):
        scenario = STRESS_SCENARIOS[index]
        pipeline.activity = f"stress scenario {index + 1} of {len(STRESS_SCENARIOS)}"
        base = evaluate(pipeline, days, config, scenario)
        cand = evaluate(pipeline, days, candidate, scenario, baseline=config)
        results.append({"scenario": asdict(scenario), "baseline": base, "candidate": cand})
        if not acceptable(base, cand, 1, improvement=False, logger_targets=config.timed_trailing_mode, stressed=True):
            return _reject(pipeline, state, "rejected_stress",
                           f"stress scenario {index + 1} {asdict(scenario)} failed: " + failed_gate(base, cand, 1, improvement=False))
        pipeline.save(state, "validating_stress", reason=f"stress scenario {index + 1} of {len(STRESS_SCENARIOS)} passed", progress=None)
    pipeline.save(state, "awaiting_forward_shadow", reason="stress passed; waiting for the forward shadow", progress=None)
    return True


def _shadow_cutoff(last_day: str, selected_at: str) -> str:
    selected = datetime.fromisoformat(selected_at)
    if selected.tzinfo is None:
        raise ValueError("shadow cutoff requires an aware selection timestamp")
    return max(last_day, selected.astimezone(EASTERN).date().isoformat())


def directional_evidence(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Pool unique non-training periods. Stress replays of the same days never add observations."""
    report: dict[str, Any] = {}
    unique_days = True
    for arm in ("baseline", "candidate"):
        periods = [part[arm].get("logger_evidence", {}).get("rows", []) for part in parts]
        combined = [row for rows in periods for row in rows]
        unique_days &= len({row["day"] for row in combined}) == len(combined)
        report[arm] = main_by_side(combined)
        for side in MAIN_SIDES:
            report[arm][side]["objective"] = summarize_tier([r for r in combined if r["direction"] == side], True)
            report[arm][side]["periods"] = sum(
                any(row["main"] and row["direction"] == side for row in rows) for rows in periods)
    report["sufficient"] = unique_days and all(
        group["trades"] >= MIN_MAIN_TRADES and group["periods"] >= MIN_SIDE_PERIODS
        for arm in ("baseline", "candidate") for group in report[arm].values())
    report["passed"] = report["sufficient"] and all(
        after["trades"] >= before["trades"] and after["net_pnl"] > 0 and after["realized_targets"] > 0
        and holds_up(before["objective"], after["objective"])
        and after["target_rate"] >= before["target_rate"]
        and after["realized_target_rate"] >= before["realized_target_rate"]
        for side in MAIN_SIDES for before, after in [(report["baseline"][side], report["candidate"][side])])
    return report


def fallback_evidence(parts: list[dict[str, Any]]) -> dict[str, Any]:
    """Carry incomplete batches across disjoint folds, holdout and shadow in chronological order."""
    report: dict[str, Any] = {}
    sufficient = True
    for arm in ("baseline", "candidate"):
        periods = [part[arm].get("logger_evidence", {}).get("rows", []) for part in parts]
        rows = [row for period in periods for row in period]
        days = [row["day"] for row in rows]
        metric = fallback_metrics(rows)
        metric["objective"] = summarize_tier(rows, False)
        metric["periods"] = sum(any(not row["main"] for row in period) for period in periods)
        for side in MAIN_SIDES:
            group = metric["by_direction"].setdefault(side, {"samples": 0})
            group["objective"] = summarize_tier([r for r in rows if r["direction"] == side], False)
            group["periods"] = sum(any(not r["main"] and r["direction"] == side for r in period)
                                   for period in periods)
            sufficient &= group["samples"] >= 5 and group["periods"] >= MIN_SIDE_PERIODS
        report[arm] = metric
        sufficient &= (days == sorted(set(days)) and metric["samples"] >= 5
                       and metric["periods"] >= MIN_SIDE_PERIODS)
    before, after = report["baseline"], report["candidate"]
    report["sufficient"] = sufficient
    # A strong side cannot offset a losing one. An established side may not disappear from the sample.
    report["side_checks"] = {}
    for side in MAIN_SIDES:
        old = before["by_direction"].get(side, {"samples": 0})
        new = after["by_direction"].get(side, {"samples": 0})
        if (min(old["samples"], new["samples"]) < 5
                or min(old["periods"], new["periods"]) < MIN_SIDE_PERIODS):
            report["side_checks"][side] = "insufficient"
            continue
        passed = (new["rate"] >= 0.8 and new["expectancy"] > 0 and new["realized_targets"] > 0
                  and holds_up(old["objective"], new["objective"])
                  and new["rate"] >= old["rate"] and new["expectancy"] >= old["expectancy"])
        report["side_checks"][side] = "passed" if passed else "failed"
    report["passed"] = (sufficient and "failed" not in report["side_checks"].values()
                        and holds_up(before["objective"], after["objective"])
                        and fallback_passed(after) and after["rate"] >= before["rate"]
                        and after["expectancy"] >= before["expectancy"])
    return report


def _complete_shadow(prior: list[dict[str, Any]], base: dict[str, Any], candidate: dict[str, Any]) -> bool:
    """Stop by counts alone. An unfavorable result cannot extend the test to include better days."""
    parts = [*prior, {"baseline": base, "candidate": candidate}]
    return (paired_count(base, candidate, selection=True) >= RECORDED_MINIMUMS["shadow"]
            and min(base.get("main_trades", 0), candidate.get("main_trades", 0)) >= MIN_MAIN_TRADES
            and directional_evidence(parts)["sufficient"] and fallback_evidence(parts)["sufficient"])


def _before_last_day(result: dict[str, Any], last: str) -> dict[str, Any]:
    rows = [row for row in result["logger_evidence"]["rows"] if row["day"] != last]
    return {"logger_evidence": {"rows": rows}, "main_trades": sum(row["main"] for row in rows),
            "by_day": {key: value for key, value in result["by_day"].items() if key != last}}


def _shadow(pipeline: Any, state: dict[str, Any], config: BotConfig, candidate: BotConfig) -> dict[str, Any]:
    """Replay days after the frozen window in order, stopping at the first prefix with enough paired trades."""
    window, need = state["window"], RECORDED_MINIMUMS["shadow"]
    base_items: list[tuple[str, dict[str, Any]]] = []
    cand_items: list[tuple[str, dict[str, Any]]] = []
    unverifiable: dict[str, list[str]] = {}
    base_keys: set[str] = set()
    cand_keys: set[str] = set()
    pipeline.activity = "replaying the forward shadow"
    # A late upload can be new to the store without being prospective. Use whole sessions after the freeze.
    cutoff = _shadow_cutoff(window["last_day"], state["candidate"]["selected_at"])
    forward = [item for item in pipeline.store.days() if item["day"] > cutoff][:RECORDED_GATES["max_shadow_days"]]
    if config.timed_trailing_mode:
        days: list[str] = []
        base_all = cand_all = combine_days([])
        for item in forward:
            days.append(item["day"])
            base_all = evaluate(pipeline, days, config)
            cand_all = evaluate(pipeline, days, candidate)
            tier = state.get("ranking_tier")
            if (_complete_shadow([*state["walk_forward"], state["holdout"]], base_all, cand_all)
                    and (not tier or ranking_evidence.enough_shadow(tier, base_all, cand_all))):
                break
        return {"baseline": base_all, "candidate": cand_all, "days": days,
                "first_day": days[0] if days else None, "last_day": days[-1] if days else None,
                "paired_trades": paired_count(base_all, cand_all, selection=True), "pairing": "same_market_day",
                "required_paired_trades": need, "unverifiable_days": {}}
    for item in forward:
        day = item["day"]
        if not item["eligible"]:
            continue
        base = pipeline.replay_day(day, config)
        problems = [key for key in ("errors", "missing_signals", "open_exposure") if base.get(key)]
        if problems:
            unverifiable[day] = problems
            continue
        cand = pipeline.replay_day(day, candidate, baseline=config)
        base_items.append((day, base))
        cand_items.append((day, cand))
        base_keys.update(f"{day}:{key}" for key in base.get("trade_keys", []))
        cand_keys.update(f"{day}:{key}" for key in cand.get("trade_keys", []))
        if len(base_keys & cand_keys) >= need:
            break
    base_all, cand_all = combine_days(base_items), combine_days(cand_items)
    days = [day for day, _ in base_items]
    return {"baseline": base_all, "candidate": cand_all, "days": days, "first_day": days[0] if days else None,
            "last_day": days[-1] if days else None, "paired_trades": len(set(base_all["trade_keys"]) & set(cand_all["trade_keys"])),
            "required_paired_trades": need, "unverifiable_days": dict(list(unverifiable.items())[:20])}


def _shadow_stage(pipeline: Any, state: dict[str, Any], config: BotConfig, candidate: BotConfig, now: datetime,
                  recorded: dict[str, Any]) -> dict[str, Any]:
    window, selected, gates, need = state["window"], state["candidate"], RECORDED_GATES, RECORDED_MINIMUMS["shadow"]
    shadow = state["shadow"] = _shadow(pipeline, state, config, candidate)
    paired = shadow["paired_trades"]
    cutoff = _shadow_cutoff(window["last_day"], selected["selected_at"])
    after = _since(pipeline.store, cutoff)
    tier = state.get("ranking_tier")
    if tier and shadow["days"]:
        # Never recycle observed forward dates as a fresh holdout, even on timeout.
        state["tested_through"] = max(state["tested_through"], shadow["days"][-1])
    if config.timed_trailing_mode:
        parts = [*state["walk_forward"], state["holdout"], shadow]
        state["directional_evidence"] = directional_evidence(parts)
        state["fallback_evidence"] = fallback_evidence(parts)
    if config.timed_trailing_mode and paired >= need:
        mains = min(shadow["baseline"].get("main_trades", 0), shadow["candidate"].get("main_trades", 0))
        directional = state["directional_evidence"]
        if mains < MIN_MAIN_TRADES or not directional["sufficient"]:
            have = min(mains, *(directional[arm][side]["trades"] for arm in ("baseline", "candidate") for side in MAIN_SIDES))
            reason = (f"forward shadow has {paired} paired trades and at least {mains} main trades per strategy; "
                      f"needs {MIN_MAIN_TRADES} main trades in shadow and {MIN_MAIN_TRADES} per direction across "
                      f"{MIN_SIDE_PERIODS} or more out-of-sample periods")
            if after >= gates["max_shadow_days"]:
                _reject(pipeline, state, "rejected_shadow", reason)
                return state
            return _finish(pipeline, state, "awaiting_forward_shadow", reason,
                           _progress("forward_shadow", have, MIN_MAIN_TRADES, "main trades",
                                     _rate(have, len(shadow["days"])), "evaluates the first complete shadow"))
        fallback = state["fallback_evidence"]
        if not fallback["sufficient"]:
            have = min(fallback[arm]["by_direction"][side]["samples"]
                       for arm in ("baseline", "candidate") for side in MAIN_SIDES)
            reason = (f"out-of-sample periods have at least {have} distinct fallback trades per strategy and side. "
                      f"Each needs five per side across at least {MIN_SIDE_PERIODS} periods")
            if after >= gates["max_shadow_days"]:
                _reject(pipeline, state, "rejected_shadow", reason)
                return state
            return _finish(pipeline, state, "awaiting_forward_shadow", reason,
                           _progress("forward_shadow", have, 5, "fallback trades",
                                     _rate(have, len(shadow["days"])), "evaluates the first complete shadow"))
    if tier and not ranking_evidence.enough_shadow(tier, shadow["baseline"], shadow["candidate"]):
        reason = f"{tier} ranking needs {ranking_evidence.SHADOW_PAIRS} paired {tier} dates in fresh shadow"
        if after >= gates["max_shadow_days"]:
            _reject(pipeline, state, "rejected_shadow", reason)
            return state
        return _finish(pipeline, state, "awaiting_forward_shadow", reason)
    if paired < need:
        if after >= gates["max_shadow_days"]:
            _reject(pipeline, state, "rejected_shadow",
                    f"only {paired} paired trades in {after} days after the window; needs {need}")
            return state
        planned = window["trades"]
        rate = _rate(paired, len(shadow["days"]), _rate(planned["holdout"] + sum(planned["folds"]) + planned["training"],
                                                         len(window["days"])))
        return _finish(pipeline, state, "awaiting_forward_shadow",
                       f"candidate passed walk-forward, holdout, significance and stress; the forward shadow (days after "
                       f"{cutoff}) has {paired} of {need} paired trades; about "
                       f"{_days_text(max(1, math.ceil((need - paired) / rate)))}",
                       _progress("forward_shadow", paired, need, "paired trades", rate, "promotes automatically if the shadow passes"))
    if not acceptable(shadow["baseline"], shadow["candidate"], need, logger_targets=config.timed_trailing_mode) or not math.isfinite(float(shadow["baseline"]["closed_drawdown"])):
        _reject(pipeline, state, "rejected_shadow",
                "forward shadow failed: " + failed_gate(shadow["baseline"], shadow["candidate"], need))
        return state
    if config.timed_trailing_mode and not state["directional_evidence"]["passed"]:
        _reject(pipeline, state, "rejected_shadow",
                "combined out-of-sample long or short main results failed coverage, +30% hit rates or positive net")
        return state
    if config.timed_trailing_mode and not state["fallback_evidence"]["passed"]:
        _reject(pipeline, state, "rejected_shadow",
                "out-of-sample fallback trades missed four net wins per five, positive expectancy or baseline performance")
        return state
    if tier:
        proof = state["ranking_evidence"] = ranking_evidence.assess(tier, parts, attempt=state.get("ranking_attempt"))
        if not proof["passed"]:
            _reject(pipeline, state, "rejected_shadow", f"{tier} failed the paired ranking improvement checks")
            return state
    last_change = state.get("last_change_day")
    waited = _since(pipeline.store, last_change) if last_change else None
    if waited is not None and waited < gates["min_interval_days"]:
        return _finish(pipeline, state, "blocked_interval",
                       f"the candidate passed every gate but only {waited} of {gates['min_interval_days']} recorded days have "
                       f"passed since the last execution change ({last_change}); it promotes afterwards",
                       _progress("interval", waited, gates["min_interval_days"], "days", 1.0, "promotes automatically"))
    live = _live_config(pipeline.root)
    if live is not None and (fixed_fingerprint(live) != fixed_fingerprint(config) or _knobs(live) != _knobs(config)):
        _archive_report(pipeline.root, f"{selected['version']}-baseline-changed", state)
        fresh = _begin(state, config)
        fresh["recorded"] = recorded
        return _finish(pipeline, fresh, "blocked_baseline_changed",
                       "the bot's live execution settings changed during the experiment; it was cancelled and the next experiment "
                       "starts from the live settings", None)
    return _promote(pipeline, state, config, now, waited)


def _promote(pipeline: Any, state: dict[str, Any], config: BotConfig, now: datetime, waited: int | None) -> dict[str, Any]:
    window, selected, shadow = state["window"], state["candidate"], state["shadow"]
    walk = [{"baseline": fold["baseline"], "candidate": fold["candidate"]} for fold in state["walk_forward"]]
    held = {"baseline": state["holdout"]["baseline"], "candidate": state["holdout"]["candidate"]}
    baselines = [state["baseline_training"], *(fold["baseline"] for fold in walk), held["baseline"], shadow["baseline"]]
    audit = {"tier": "recorded", "coverage_mode": COVERAGE, "source": SOURCE, "ready": True, "dataset_id": window["dataset_id"],
             **({"entry_policy": entry_policy(config)} if config.timed_trailing_mode else {}),
             "fingerprint": window["fingerprint"], "first_day": window["first_day"], "last_day": window["last_day"],
             "trading_days": len(window["days"]), "day_hashes": window["days"],
             "directions": "observed_borrow" if config.timed_trailing_mode else "long_only",
             "provenance_scope": "Recorded by the bot's own recorder and fingerprinted by file hash; no vendor provenance, "
                                 "delisted universe or borrow history exists."}
    promotion = {"version": selected["version"], "parameters": selected["parameters"], "previous": _knobs(config),
                 "selected_at": selected["selected_at"], "promoted_at": now.isoformat(),
                 "policy": POLICY, "fixed_fingerprint": fixed_fingerprint(config),
                 "tier": "recorded", "rollback_trades": RECORDED_MINIMUMS["shadow"],
                 "rollback_drawdown": max(float(result["closed_drawdown"]) for result in baselines),
                 "training": {"baseline": state["baseline_training"], "candidate": selected["training"]},
                 "evidence": {"audit": audit, "walk_forward": walk, "holdout": held, "significance": state["significance"],
                              **({"directional_evidence": state["directional_evidence"],
                                  "fallback_evidence": state["fallback_evidence"]} if config.timed_trailing_mode else {}),
                              "stress": state["stress"],
                              "shadow": {key: shadow[key] for key in ("baseline", "candidate", "paired_trades", "days")},
                              "interval": {"days_since_last_change": waited, "required": RECORDED_GATES["min_interval_days"]}}}
    if state.get("ranking_tier"):
        promotion["evidence"]["ranking_evidence"] = state["ranking_evidence"]
        if (not valid_recorded_promotion(promotion)
                or not ranking_evidence.authorized(pipeline.root, promotion)
                or not ranking_policy.bound(pipeline.root, promotion["previous"], selected["parameters"],
                                            min(window["training_days"]), offline=True)):
            _reject(pipeline, state, "rejected_shadow", "ranking replay, model journal or paired evidence changed")
            return state
    write_json(pipeline.root / "promotion.json", promotion)
    state["last_change_day"] = now.astimezone(EASTERN).date().isoformat()
    probation = ("Confirmation requires five main and five fallback paper trades within 30 trades."
                 if config.timed_trailing_mode else "")
    return _finish(pipeline, state, "promoted",
                   f"Promotion {selected['version']} applies while flat. Rollback checks begin after "
                   f"{RECORDED_MINIMUMS['shadow']} trades. {probation}".rstrip(), None)


def valid_recorded_promotion(promotion: Any) -> bool:
    """Re-derive every recorded-tier gate from the promotion's own evidence (nothing in it is trusted)."""
    try:
        if (not isinstance(promotion, dict) or promotion["policy"] != POLICY or promotion.get("tier") != "recorded"
                or promotion.get("promotion_eligible", True) is not True
                or not valid_parameters(promotion["parameters"]) or not valid_parameters(promotion["previous"])
                or promotion["parameters"] == promotion["previous"]):
            return False
        quotas, gates = RECORDED_MINIMUMS, RECORDED_GATES
        joint = "selection_profile" in promotion["parameters"]
        if joint != ("selection_profile" in promotion["previous"]):
            return False
        if joint and (not ranking_policy.valid(promotion["parameters"]) or not ranking_policy.valid(promotion["previous"])):
            return False
        tier = ranking_policy.change(promotion["previous"], promotion["parameters"])
        evidence = promotion["evidence"]
        audit = evidence["audit"]
        hashes = audit["day_hashes"]
        if (audit["ready"] is not True or audit.get("tier") != "recorded" or audit.get("coverage_mode") != COVERAGE
                or any(item.get("promotion_eligible", True) is not True for item in (evidence, audit))
                or audit.get("source") != SOURCE or not isinstance(hashes, dict) or audit["trading_days"] != len(hashes)
                or len(hashes) < gates["min_eligible_days"] or not all(isinstance(value, str) and value for value in hashes.values())
                or audit["fingerprint"] != window_fingerprint(hashes) or audit["first_day"] != min(hashes)
                or audit["last_day"] != max(hashes)):
            return False
        expected = _candidate_version(promotion["parameters"], audit["fingerprint"], promotion["fixed_fingerprint"])
        if promotion["version"] != expected or promotion["rollback_trades"] != quotas["shadow"]:
            return False
        training = promotion["training"]
        if not acceptable(training["baseline"], training["candidate"], quotas["training"], logger_targets=joint):
            return False
        folds, held = evidence["walk_forward"], evidence["holdout"]
        if len(folds) != FOLDS or not all(acceptable(fold["baseline"], fold["candidate"], quotas["validation"], improvement=False,
                                                  logger_targets=joint)
                                          for fold in folds):
            return False
        if not acceptable(held["baseline"], held["candidate"], quotas["holdout"], improvement=False, logger_targets=joint):
            return False
        previous = ""
        for part in (training, *folds, held):
            days = sorted(part["baseline"]["by_day"])
            if (not days or set(days) != set(part["candidate"]["by_day"]) or not set(days) <= hashes.keys()
                    or days[0] <= previous):
                return False
            previous = days[-1]
        if tier and (audit["first_day"] != min(training["baseline"]["by_day"])
                     or previous != audit["last_day"]
                     or set(hashes) != {day for part in (training, *folds, held) for day in part["baseline"]["by_day"]}):
            return False
        if not significance(promotion["version"], [*folds, held])["passed"]:
            return False
        from .validation_health import clusters
        if joint and not clusters([*folds, held], promotion["version"])["passed"]:
            return False
        stress = evidence["stress"]
        if (len(stress) != len(STRESS_SCENARIOS)
                or not all(item.get("scenario") == asdict(scenario)
                           and acceptable(item["baseline"], item["candidate"], 1, improvement=False, logger_targets=joint, stressed=True)
                           for item, scenario in zip(stress, STRESS_SCENARIOS))):
            return False
        shadow = evidence["shadow"]
        base, cand, days = shadow["baseline"], shadow["candidate"], shadow["days"]
        paired = paired_count(base, cand, selection=joint)
        cutoff = _shadow_cutoff(audit["last_day"], promotion["selected_at"])
        if (not days or len(days) > gates["max_shadow_days"] or days != sorted(set(days))
                or days[0] <= cutoff or set(base["by_day"]) != set(days)
                or set(cand["by_day"]) != set(days) or shadow["paired_trades"] != paired or paired < quotas["shadow"]
                or not acceptable(base, cand, quotas["shadow"], logger_targets=joint) or not math.isfinite(float(base["closed_drawdown"]))):
            return False
        if joint:
            # Replaying easier days under stress or regrouping losses across five-trade
            # boundaries can hide a failed logger. Check the underlying days and order.
            for part in (training, *folds, held, *stress, shadow):
                if part.get("promotion_eligible", True) is not True:
                    return False
                for arm in ("baseline", "candidate"):
                    rows = part[arm]["logger_evidence"]["rows"]
                    if [row["day"] for row in rows] != sorted(row["day"] for row in rows):
                        return False
            if any(set(item[arm]["by_day"]) != set(held[arm]["by_day"])
                   for item in stress for arm in ("baseline", "candidate")):
                return False
            directional = directional_evidence([*folds, held, shadow])
            if not directional["passed"] or directional != evidence["directional_evidence"]:
                return False
            fallback = fallback_evidence([*folds, held, shadow])
            if not fallback["passed"] or fallback != evidence["fallback_evidence"]:
                return False
            if not ranking_policy.eligible(promotion["previous"], promotion["parameters"], training,
                                           [*folds, held, shadow], stress, evidence.get("ranking_evidence")):
                return False
            prefix_base, prefix_cand = _before_last_day(base, days[-1]), _before_last_day(cand, days[-1])
            if (_complete_shadow([*folds, held], prefix_base, prefix_cand)
                    and (not tier or ranking_evidence.enough_shadow(tier, prefix_base, prefix_cand))):
                return False
        waited = evidence["interval"]["days_since_last_change"]
        if evidence["interval"]["required"] != gates["min_interval_days"] or (waited is not None and waited < gates["min_interval_days"]):
            return False
        worst = max(float(result["closed_drawdown"]) for result in
                    (training["baseline"], *(fold["baseline"] for fold in folds), held["baseline"], base))
        return 0.0 <= worst <= 1.0 and abs(float(promotion["rollback_drawdown"]) - worst) < 1e-9
    except (KeyError, TypeError, ValueError, AttributeError, ArithmeticError):
        return False
