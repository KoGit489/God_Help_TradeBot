"""Audit the prescribed trailing policy on observed execution paths, not OHLC peaks."""

from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from .config import STRATEGY_EPOCH, BotConfig
from .recorded_history import seeded_window
from .research import (LAB_FINDINGS_VERSION, STRESS_SCENARIOS, ResearchPipeline, _archive_report, entry_policy, fixed_fingerprint,
                       _BudgetExceeded, read_json, write_json)
from .trailing import TRAILING_RULES

BLOCKERS = ("errors", "missing_signals", "entry_quote_gaps", "trailing_quote_gaps", "truncated_trailing_replay",
            "open_exposure", "borrow_gaps", "review_seed_gaps")


def run_trailing_lab(root: Path, data: Path, config: BotConfig, moment: datetime,
                     log: Callable, *, budget_seconds: float, starting_cash: float) -> dict[str, Any]:
    pipeline = ResearchPipeline(root, data, budget_seconds=budget_seconds)
    pipeline.deadline = pipeline.started + budget_seconds
    pipeline.work = {"replays": 0, "cache_hits": 0, "skipped": 0}
    previous = read_json(root / "strategy-lab.json")
    fingerprint = fixed_fingerprint(config)
    if previous is not None and previous.get("fixed_fingerprint") != fingerprint:
        _archive_report(root, "strategy-lab-before-trailing", previous)
    for filename in ("lab-findings.json", "strategy-lab-state.json"):
        old = read_json(root / filename)
        if old is not None and old.get("strategy_epoch") != STRATEGY_EPOCH:
            _archive_report(root, filename.replace(".json", "") + "-before-trailing", old)
    inventory = pipeline.store.refresh(moment.date(), deadline=pipeline.deadline, clock=pipeline.clock)
    inventory["any_price_book_days"] = inventory["eligible_days"]
    inventory["eligible_days"] = inventory["band_eligible_days"]
    days = [item["day"] for item in seeded_window(pipeline.store.days()[-180:])]
    report: dict[str, Any] = {
        "version": 1, "strategy_epoch": STRATEGY_EPOCH, "rules": TRAILING_RULES, "fixed_fingerprint": fingerprint,
        "generated_at": moment.isoformat(), "status": "waiting_for_data", "days": days,
        "inventory": inventory, "published": {}, "starting_cash": starting_cash,
        "entry_policy": entry_policy(config),
        "exit_policy": ("10% initial stop; 1% bot-managed GTC stop-market from 10:00 ET; "
                        "closing-minute market exit if the trail is not hit"),
        "limits": [
            "fixed policy audit, not a search for another trail percentage, activation time or closing exit",
            "observed quotes and the production monitor; no OHLC ordering assumption; a market exit whose "
            "recorded path ends fills once against the last observed book (with modeled slippage and fees)",
            "bar archives still support entry studies, but cannot establish the path of a 1% trailing stop",
            "dated Webull depth without a trade uses bid for long stops and ask for short stops, never a midpoint fill",
            "share-limit stresses model per-order rejections, not known historical limits; the 99,999-share stress "
            "uses 10x starting capital on the same recorded depth to exercise full-size requests",
            "shorts use observed historical borrow; missing borrow decisions block promotion",
            "only observed decision polls are replayed; no end-of-day winner list or inferred depth; "
            "the best eligible affordable read is decided by the production monitor using simulated buying power",
            "missing held-price paths and positions still open at the data boundary are unresolved",
            "joint selection/execution promotions require all three logger targets, training, three folds, holdout, "
            "stresses and prospective shadow; the lab audit cannot bypass those gates",
        ],
    }
    log("lab_start", f"{TRAILING_RULES}; {len(days)} recorded days; fixed policy, no peak studies")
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
            log("lab_trailing", f"simulated trades={base['trades']}; net_pnl={base['net_pnl']:.2f}; "
                               f"share-limit retries={base.get('share_limit_retries', 0)}; "
                               f"same-session exits={base['on_time_exit_rate']:.0%}; "
                               f"unresolved={','.join(blockers) or 'none'}; no parameters published")
    except _BudgetExceeded:
        report["status"] = "time_budget_exceeded"
        log("lab_progress", "recorded replay budget reached; completed windows cached for the next run")
    report["work"] = pipeline.work
    research = read_json(root / "report.json", {})
    report["joint_research"] = {key: research[key] for key in
                                ("status", "reason", "training_search", "progress", "significance", "shadow")
                                if key in research}
    summary = (f"{TRAILING_RULES}: {report['status']}; fixed 10:00 / 1% trail with closing-minute market exit, "
               "no peak-settings promotion")
    write_json(root / "strategy-lab.json", report)
    write_json(root / "lab-findings.json", {
        "version": LAB_FINDINGS_VERSION, "strategy_epoch": STRATEGY_EPOCH, "checked_at": moment.isoformat(),
        "parameters": {}, "summary": summary, "rules": TRAILING_RULES,
    })
    log("lab_decision", summary)
    return report
