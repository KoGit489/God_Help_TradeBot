"""Audit the prescribed bracket exit policy on observed execution paths, not OHLC peaks."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import STRATEGY_EPOCH, BotConfig
from .recorded_history import seeded_window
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
        label = "before-directional" if str(previous.get("strategy_epoch", "")).startswith("bracket") else "before-brackets"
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
    inventory["eligible_days"] = inventory["replay_window"]["eligible_days"]
    days = [item["day"] for item in seeded_window(pipeline.store.days()[-180:])]
    report: dict[str, Any] = {
        "version": 3, "strategy_epoch": STRATEGY_EPOCH, "rules": BRACKET_RULES, "fixed_fingerprint": fingerprint,
        "generated_at": moment.isoformat(), "status": "waiting_for_data", "days": days,
        "inventory": inventory, "published": {}, "starting_cash": starting_cash,
        "entry_policy": entry_policy(config),
        "exit_policy": ("main: broker-held +30% take-profit and 10% stop-loss bracket per filled chunk "
                        "(long 130%/90%, short 70%/110% of entry), never "
                        "repriced; the first leg to execute liquidates the rest; fallback: no stop, no target; "
                        "closing-minute market exit for anything still open"),
        "limits": [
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
            "missing held-price paths and positions still open at the data boundary are unresolved",
            "joint selection/execution promotions require all three logger targets, training, three folds, holdout, "
            "stresses and prospective shadow; the lab audit cannot bypass those gates",
        ],
    }
    from .historical_study import summary as price_summary
    prices = price_summary(root / "webull")
    if prices:
        report["historical_prices"] = prices
        log("historical_prices", f"{prices['status']} | historical price observations only, excluded from promotions")
    from .shadow_study import summary as shadow_summary
    parallel = shadow_summary(root)
    if parallel:
        report["parallel_research"] = parallel
        log("parallel_research", f"{parallel['status']} | independent paper candidates excluded from promotions")
    log("lab_start", f"{BRACKET_RULES}; {len(days)} recorded days; fixed policy, no peak studies")
    try:
        if inventory["pending_compaction"]:
            raise _BudgetExceeded("compacting recorded days")
        if days:
            base = pipeline.replay_window(days, config, starting_cash=starting_cash)
            report["baseline"] = base
            blockers = [key for key in BLOCKERS if base.get(key)]
            if base.get("logger_evidence", {}).get("missing_boards"):
                blockers.append("missing_final_boards")
            report["blockers"] = blockers
            report["status"] = "incomplete_evidence" if blockers else "measured" if base["trades"] else "waiting_for_trades"
            report["stress"] = []
            for scenario in STRESS_SCENARIOS:
                result = pipeline.replay_window(days, config, scenario, starting_cash=starting_cash)
                report["stress"].append({"scenario": asdict(scenario), "result": result,
                                         "blockers": [key for key in BLOCKERS if result.get(key)]})
            log("lab_execution", f"simulated trades={base['trades']} (main={base.get('main_trades', 0)}, "
                                 f"fallback={base.get('fallback_trades', 0)}); +30% targets hit="
                                 f"{base.get('target_exits', 0)}/{base.get('main_trades', 0)}; "
                                 f"realized +30% gross={base.get('realized_targets', 0)}/{base.get('main_trades', 0)}; "
                                 f"stops={base.get('stop_exits', 0)}; net_pnl={base['net_pnl']:.2f}; "
                                 f"share-limit retries={base.get('share_limit_retries', 0)}; "
                                 f"same-session exits={base['on_time_exit_rate']:.0%}; "
                                 f"unresolved={','.join(blockers) or 'none'}; no parameters published")
            for side, group in base.get("main_by_side", {}).items():
                log("lab_execution", f"main {side} trades={group['trades']} target triggers={group['target_exits']} "
                                     f"realized +30% gross={group['realized_targets']} stops={group['stop_exits']} "
                                     f"net_pnl={group['net_pnl']:.2f}")
    except _BudgetExceeded:
        report["status"] = "time_budget_exceeded"
        log("lab_progress", "recorded replay budget reached; completed windows cached for the next run")
    report["work"] = pipeline.work
    research = read_json(root / "report.json", {})
    report["joint_research"] = {key: research[key] for key in
                                ("status", "reason", "training_search", "progress", "significance", "shadow", "directional_evidence")
                                if key in research and research.get("fixed_fingerprint") == fingerprint}
    summary = (f"{BRACKET_RULES}: {report['status']}; fixed +30% / -10% broker bracket with closing-minute "
               "market exit, no peak-settings promotion")
    write_json(root / "strategy-lab.json", report)
    write_json(root / "lab-findings.json", {
        "version": LAB_FINDINGS_VERSION, "strategy_epoch": STRATEGY_EPOCH, "checked_at": moment.isoformat(),
        "parameters": {}, "summary": summary, "rules": BRACKET_RULES,
    })
    log("lab_decision", summary)
    return report
