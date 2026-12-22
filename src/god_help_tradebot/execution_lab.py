"""Audit the prescribed bracket exit policy on observed execution paths, not OHLC peaks."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import STRATEGY_EPOCH, BotConfig
from .logger_evidence import LOGGER_RULES, fallback_passed
from .recorded_history import replay_coverage, replay_days
from .rolling_reviews import compact
from .research import (LAB_FINDINGS_VERSION, STRESS_SCENARIOS, ResearchPipeline, _archive_report, entry_policy, fixed_fingerprint,
                       _BudgetExceeded, read_json, write_json)
from .exits import BRACKET_RULES

BLOCKERS = ("errors", "missing_signals", "entry_quote_gaps", "exit_quote_gaps", "truncated_exit_replay",
            "open_exposure", "borrow_gaps", "review_seed_gaps")


def run_execution_lab(root: Path, data: Path, config: BotConfig, moment: datetime,
                     log: Callable, *, budget_seconds: float, starting_cash: float) -> dict[str, Any]:
    pipeline = ResearchPipeline(root, data, budget_seconds=budget_seconds)
    pipeline.deadline = pipeline.started + budget_seconds
    pipeline.work = {"replays": 0, "cache_hits": 0, "skipped": 0}
    previous = read_json(root / "strategy-lab.json")
    fingerprint = fixed_fingerprint(config)
    if previous is not None and previous.get("fixed_fingerprint") != fingerprint:
        epoch = str(previous.get("strategy_epoch", ""))
        label = ("before-4pct-fallback" if epoch == "dual-session-v3" else
                 "before-dual-session" if epoch.startswith("bracket") else "before-brackets")
        _archive_report(root, f"strategy-lab-{label}", previous)
    for filename in ("lab-findings.json", "strategy-lab-state.json"):
        old = read_json(root / filename)
        if old is not None and old.get("strategy_epoch") != STRATEGY_EPOCH:
            _archive_report(root, filename.replace(".json", "") + "-before-brackets", old)
    inventory = pipeline.store.refresh(moment.date(), deadline=pipeline.deadline, clock=pipeline.clock)
    forward = read_json(root / "webull" / "forward.json", {})
    if forward:
        outcomes = forward.get("outcomes", {})
        inventory["forward_bars"] = {
            "day": forward["day"], "scheduled": len(forward.get("symbols", forward.get("shortlist", []))),
            "attempted": len(outcomes), "current_pages": sum(o.get("status") == "recorded" for o in outcomes.values()),
            "promotion_eligible": False,
        }
    inventory["any_price_book_days"] = inventory["eligible_days"]
    research = read_json(root / "report.json", {})
    boundary = research.get("ranking_since") if research.get("fixed_fingerprint") == fingerprint else None
    window = replay_days(pipeline.store.days(), boundary)
    inventory["replay_window"] = replay_coverage(window)
    inventory["eligible_days"] = inventory["replay_window"]["eligible_days"]
    days = [item["day"] for item in window]
    report: dict[str, Any] = {
        "version": 4, "strategy_epoch": STRATEGY_EPOCH, "rules": BRACKET_RULES, "fixed_fingerprint": fingerprint,
        "logger_rules": LOGGER_RULES,
        "generated_at": moment.isoformat(), "status": "waiting_for_data", "days": days,
        "inventory": inventory, "published": {}, "starting_cash": starting_cash,
        "entry_policy": entry_policy(config),
        "current_rankings": {"main": "ABCDEFGHI"[config.main_ranking], "fallback": "ABCDEFGHI"[config.fallback_ranking]},
        "exit_policy": ("Broker-held brackets per filled chunk use +30%/-10% for main and +4%/-2% for fallback. "
                        "The first leg to execute triggers liquidation of the remaining shares. "
                        "Anything still open receives a closing-minute market exit"),
        "limits": [
            "Execution paths measure sampled bid and ask excursions through the first exit. Hypothetical paths, "
            "paired alternatives and sealed validation blocks cannot change orders, logger results or promotion.",
            "Automatic ranking changes require separate full-size execution replays of A-I on recorded days. "
            "Diagnostic bars, one-share results and shortlist hit rates cannot satisfy an execution gate.",
            "fixed policy audit, not a search for another target, stop percentage or closing exit",
            "observed quotes and the production monitor; a market exit can consume only fresh unused book depth "
            "when data ends; missing closing books or insufficient depth can leave an unresolved exit",
            "target_exits counts triggers; realized_targets counts whole-position gross returns of +30% or more "
            "before fees, including any residual shares liquidated at market",
            "main_by_side separates long and short outcomes. A null rate means no observations in that direction. "
            "Each direction must independently pass the combined out-of-sample gates for joint promotion",
            "bar archives still support entry studies, but cannot establish which bracket leg executes first",
            "dated Webull depth without a trade uses bid for long stops and ask for short stops, never a midpoint fill",
            "share-limit stresses model per-order rejections, not known historical limits; the 99,999-share stress "
            "uses 10x starting capital on the same recorded depth to exercise full-size requests",
            "shorts require dated borrow evidence or a matched sandbox short fill for that exact decision; "
            "a submission alone never counts and simulated shorts cannot exceed shares confirmed by the quote time",
            "only observed decision polls are replayed; no end-of-day winner list or inferred depth; "
            "the best eligible affordable read is decided by the production monitor using simulated buying power",
            "the baseline must reproduce each paper selection using its separate ranking, validation and submission "
            "books. Quantity differences can reflect normalized capital or the earlier depth-capped policy",
            "allocation calibration pairs follow-ups separately from first orders. Priced shares reflect observed "
            "fills, not requested size or a claim that the entire starting budget was invested",
            "a placement stress refuses two consecutive bracket requests. Entry requests can exceed displayed "
            "shares. Only confirmed size refusals trigger halving, with another submission check for each retry. "
            "Simulated fills consume fresh available depth, and a pending remainder can remain unfilled",
            "five distinct fallback sessions in each direction across two or more periods are required for promotion",
            "missing held-price paths and positions still open at the data boundary are unresolved",
            "joint selection/execution promotions require all four logger targets, training, three folds, holdout, "
            "stresses and prospective shadow. The lab audit cannot bypass those gates",
            "fallback wins and expectancy include modeled fees. Each batch of five needs four net winners "
            "and positive net P&L. The pooled out-of-sample test counts each day once",
            "Rolling reviews count one observation per session per metric. The last 20 sessions and "
            "preceding 20 monitor changes. Missing board grades stay unknown. These reviews cannot promote.",
        ],
    }
    from .historical_study import summary as price_summary
    prices = price_summary(root / "webull")
    if prices:
        report["historical_prices"] = prices
        log("historical_prices", f"{prices['status']} | historical price observations only, excluded from promotions")
    from .shadow_study import summary as shadow_summary
    parallel = shadow_summary(root)
    from .learning_audit import summary as learning_summary
    report["adaptive_learning"] = learning_summary(parallel, inventory)
    report["paper_bracket_research"] = parallel.get("bracket_research", {})
    if parallel:
        report["parallel_research"] = parallel
        log("adaptive_learning", f"{report['adaptive_learning']['status']} | "
                                f"{inventory['eligible_days']} entry quote days | observations only")
        trials = parallel.get("finalist_research", {})
        if trials:
            log("finalist_research", f"{trials['status']} | A-G predeclared comparisons excluded from promotions")
        for tier, review in parallel.get("signal_learning", {}).items():
            sides = review.get("diagnostics", {}).get("sides", {})
            log("signal_learning", f"{tier} {review['status']} | directional sessions "
                                   f"{ {k: v['days'] for k, v in sides.items()} } | diagnostic only")
        log("parallel_research", f"{parallel['status']} | independent paper candidates excluded from promotions")
    log("lab_start", f"{BRACKET_RULES}; {len(days)} recorded days; fixed policy, no peak studies")
    try:
        if inventory["pending_compaction"]:
            raise _BudgetExceeded("compacting recorded days")
        if days:
            base = pipeline.replay_window(days, config, starting_cash=starting_cash)
            report["baseline"] = base
            report["baseline_bracket_research"] = base.get("bracket_research", {})
            report["baseline_quality_review"] = base.get("quality_review", {})
            if base.get("rolling_reviews"):
                log("lab_execution", f"rolling reviews={compact(base['rolling_reviews'])}")
            from .validation_health import execution_fit
            report["execution_calibration"] = execution_fit(
                data.parent / "equity_performance.orders.log", base.get("first_entries", {}), days,
                allocations=base.get("allocation_by_day", {}))
            for tier, result in base.get("target_objectives", {}).items():
                log("lab_execution", f"{tier} realized targets={result['realized_targets']}/{result['trades']} "
                                     f"profitable closing misses={result['positive_closes']}/{result['misses']} "
                                     f"net share of target across misses={result['net_target_fraction']}")
            from .decision_trace import reliable
            blockers = [key for key in BLOCKERS if base.get(key)]
            if not reliable(base, baseline=True):
                blockers.append("decision_reproduction")
            if base.get("logger_evidence", {}).get("missing_boards"):
                blockers.append("missing_final_boards")
            report["blockers"] = blockers
            report["status"] = "incomplete_evidence" if blockers else "measured" if base["trades"] else "waiting_for_trades"
            report["stress"] = []
            for scenario in STRESS_SCENARIOS:
                result = pipeline.replay_window(days, config, scenario, starting_cash=starting_cash)
                issues = [key for key in BLOCKERS if result.get(key)]
                if not reliable(result):
                    issues.append("decision_inputs")
                report["stress"].append({"scenario": asdict(scenario), "result": result, "blockers": issues})
            log("lab_execution", f"simulated trades={base['trades']} (main={base.get('main_trades', 0)}, "
                                 f"fallback={base.get('fallback_trades', 0)}); +30% targets hit="
                                 f"{base.get('target_exits', 0)}/{base.get('main_trades', 0)}; "
                                 f"realized +30% gross={base.get('realized_targets', 0)}/{base.get('main_trades', 0)}; "
                                 f"stops={base.get('stop_exits', 0)}; net_pnl={base['net_pnl']:.2f}; "
                                 f"share-limit retries={base.get('share_limit_retries', 0)}; "
                                 f"entry requests above displayed depth={base.get('entry_requests_above_displayed', 0)}; "
                                 f"same-session exits={base['on_time_exit_rate']:.0%}; "
                                 f"unresolved={','.join(blockers) or 'none'}; no parameters published")
            for side, group in base.get("main_by_side", {}).items():
                log("lab_execution", f"main {side} trades={group['trades']} target triggers={group['target_exits']} "
                                     f"realized +30% gross={group['realized_targets']} stops={group['stop_exits']} "
                                     f"net_pnl={group['net_pnl']:.2f}")
            fallback = base.get("logger_evidence", {}).get("metrics", {}).get("fallback")
            if fallback is not None:
                status = ("pending" if fallback["samples"] < 5 else
                          "passed" if fallback_passed(fallback) else "failed")
                report["fallback_logger"] = {"status": status, **fallback}
                log("lab_execution", f"fallback net wins={fallback['hits']}/{fallback['samples']} "
                                     f"realized +4% gross={fallback['realized_targets']} "
                                     f"net_pnl={fallback['net_pnl']:.2f} expectancy={fallback['expectancy']} "
                                     f"four-of-five and positive net={status}")
    except _BudgetExceeded:
        report["status"] = "time_budget_exceeded"
        log("lab_progress", "recorded replay budget reached; completed windows cached for the next run")
    report["work"] = pipeline.work
    from .validation_health import detection, forecast, readiness
    report["detection_study"] = detection(root, research if research.get("fixed_fingerprint") == fingerprint else {})
    report["execution_readiness"] = readiness(window, report.get("baseline"), blockers=report.get("blockers", []))
    report["validation_progress"] = forecast(
        research if research.get("fixed_fingerprint") == fingerprint else {}, report.get("baseline"))
    report["joint_research"] = {key: research[key] for key in
                                ("status", "reason", "training_search", "progress", "significance", "shadow",
                                 "directional_evidence", "fallback_evidence", "ranking_tier", "ranking_evidence")
                                if key in research and research.get("fixed_fingerprint") == fingerprint}
    summary = (f"{BRACKET_RULES} {report['status']} with main +30%/-10% and fallback +4%/-2% "
               "broker brackets, closing-minute market exit and four performance loggers")
    write_json(root / "strategy-lab.json", report)
    write_json(root / "lab-findings.json", {
        "version": LAB_FINDINGS_VERSION, "strategy_epoch": STRATEGY_EPOCH, "checked_at": moment.isoformat(),
        "parameters": {}, "summary": summary, "rules": BRACKET_RULES,
    })
    log("lab_decision", summary)
    return report
