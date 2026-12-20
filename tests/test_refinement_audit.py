"""Permanent post-probation surveillance never grants permission for another strategy."""
from dataclasses import asdict, replace
from datetime import timedelta
from decimal import Decimal

import pytest
import recorded_days as rd
from test_ranking_promotion import execution_result, BASE

from god_help_tradebot import MonitorLoop, PaperBroker, refinement_audit as audit
from god_help_tradebot.config import STRATEGY_EPOCH
from god_help_tradebot.logger_evidence import main_by_side, summarize
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.paper import OrderSide, OrderType, Position
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.research import (ExecutionController, ResearchPipeline, fixed_fingerprint, read_json,
                                       research_parameters, write_json)
from god_help_tradebot.state import EquityPerformanceStore


def results(days, config, tier, weak=True):
    result = execution_result(days, config, tier, 4)
    old = getattr(config, tier + "_ranking") == 0
    rows = result["logger_evidence"]["rows"]
    for row in rows:
        affected = row["main"] == (tier == "main")
        hit = not weak or old or not affected
        row.update(win=hit, realized_target=hit, net_pnl=10. if hit else -10.)
        if row["main"]:
            row["target"] = hit
        else:
            row["exit_trigger"] = "take_profit_order" if hit else "closing_minute"
        if not hit:
            row.update(closing_minute_fill=True, entry_dollars=1000.)
        result["by_day"][row["day"]]["net_pnl"] = row["net_pnl"]
    hits = sum(r["main"] and r["target"] for r in rows)
    n = result["main_trades"]
    result["logger_evidence"].update(summarize(rows))
    result.update(main_by_side=main_by_side(rows), net_pnl=sum(r["net_pnl"] for r in rows),
                  win_rate=sum(r["win"] for r in rows)/len(rows), target_rate=hits/n, target_exits=hits,
                  realized_targets=hits, realized_target_rate=hits/n)
    return result


def setup(tmp_path, tier="main", *, write=True, healthy_first=False):
    root, data = tmp_path/"research", tmp_path/"data"
    days = rd.trading_days(81)
    now = [rd.at(days[0], "18:00:00")]
    config = replace(BASE, **{tier + "_ranking": 4})
    ledger = EquityPerformanceStore(tmp_path/"account.json", "paper")
    ledger.start_daily_reviews(now[0])
    ledger.data["execution_refinements"]["active"] = {
        "version": "v1", "probation": True, "confirmed": True, "parameters": research_parameters(config),
        "fixed_fingerprint": fixed_fingerprint(config), "ranking_tier": tier,
        "previous": research_parameters(BASE), "through_trade": 0, "rollback_trades": 8, "baseline_drawdown": .5}
    loop = MonitorLoop(PaperBroker(10000), config, performance_store=ledger, now_provider=lambda: now[0],
                       recorder=SessionRecorder(data))
    controller = ExecutionController(root)
    controller.tick(loop, LoopSummary())
    plan = read_json(root/"continuity"/"plan.json")
    assert plan["start"] == days[0].isoformat()
    assert plan["offset"] == 0
    calls = []

    def evaluator(timeline, settings, directory, stress, **kw):
        dates = sorted({s["time"][:10] for s in timeline})
        calls.append((dates, settings))
        return results(dates, settings, tier, not healthy_first or dates[0] > days[20].isoformat())

    pipeline = ResearchPipeline(root, data, evaluator=evaluator)
    pipeline.initialize(config)
    write_json(root/"active-baseline.json", asdict(config))
    pipeline.work["cache_hits"] = 0
    for i, day in enumerate(days[1:41]):
        if write:
            rd.write_day(data, day)
        new = (i % 4 < 2) == (tier == "main")
        row = dict(symbol=("NEW" if new else "OLD") + day.strftime("%Y%m%d"), direction="short" if i % 2 else "long",
                   strategy=STRATEGY_EPOCH, fallback=i % 4 >= 2, opened_at=rd.at(day,"10:00:00").isoformat(),
                   entry_quantity=10, exit_quantity=10, realized_pnl_usd="-10", outcome="loss",
                   entry_notional="100", exit_notional="110" if i % 2 else "90", trade_id=str(i),
                   daily_peak=True, closed_at=rd.at(day, "15:59:05").isoformat())
        ledger.data["trades"].append(row)
    ledger.save()
    return pipeline, loop, now, days[1:], calls


def run(pipeline, now, days, count):
    now[0] = rd.after(days[count-1], hour=1)
    pipeline.store.refresh(now[0].date())
    audit.audit(pipeline, now[0])
    return read_json(pipeline.root/"continuity"/"report.json")


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_full_lifecycle_freezes_disjoint_halves_then_reverts_only_while_flat(tmp_path, tier):
    pipe, loop, now, days, calls = setup(tmp_path, tier)
    assert run(pipe, now, days, 19)["status"] == "collecting" and not calls
    half = run(pipe, now, days, 20)
    assert half["status"] == "collecting" and len(calls) == 2
    first = pipe.root/"continuity"/half["identity"][:20]/"000001.json"
    original = first.read_bytes()
    for n in [20, 21, 36, 39]:
        assert run(pipe, now, days, n)["status"] == "collecting" and len(calls) == 2
    report = run(pipe, now, days, 40)
    assert report["status"] == "revert", report
    assert first.read_bytes() == original and len(calls) == 4
    assert calls[0][0] == calls[1][0] and calls[2][0] == calls[3][0]
    assert max(calls[0][0]) < min(calls[2][0])
    assert sum(r["samples"] for r in report["cohorts"]["baseline"].values()) == 40
    assert report["tail"] < report["alpha"] and report["promotion_eligible"] is False
    assert not (pipe.root/"promotion.json").exists()
    assert run(pipe, now, days, 40) == report and len(calls) == 4
    ledger = loop.performance_store
    config = loop._base_config
    controller = ExecutionController(pipe.root)
    loop.broker.positions["OTHER"] = Position(1, Decimal("10"))
    controller.tick(loop, LoopSummary())
    assert loop._base_config == config
    loop.broker.positions.clear()
    loop._maintenance_block_promotion = True
    summary = LoopSummary()
    ExecutionController(pipe.root).tick(loop, summary)
    assert loop._base_config == BASE
    assert ledger.data["execution_refinements"]["active"] is None
    assert len(ledger.data["trades"]) == 40
    assert ledger.data["execution_refinements"]["rejected"] == ["v1"]
    event = read_json(pipe.root/"rollback.json")
    assert event["reason"] == "confirmed_deterioration" and event["ranking_tier"] == tier
    assert event["evidence"] == report["evidence"] and first.read_bytes() == original
    assert read_json(pipe.root/"continuity"/"plan.json") is None
    assert len(EquityPerformanceStore(ledger.path, "paper").data["trades"]) == 40


def test_one_bad_period_never_suffices(tmp_path):
    pipe, loop, now, days, calls = setup(tmp_path, healthy_first=True)
    report = run(pipe, now, days, 40)
    assert report["status"] == "healthy" and not report["checks"]["sustained"]
    assert not audit.review(pipe.root, loop, LoopSummary())


def test_missing_recordings_cannot_be_backfilled_to_rejudge_a_failed_window(tmp_path):
    pipe, loop, now, days, _ = setup(tmp_path, write=False)
    report = run(pipe, now, days, 40)
    assert report["status"] == "incomplete_evidence"
    for day in days[:40]:
        rd.write_day(pipe.live_data, day)
    assert run(pipe, now, days, 40)["status"] == "incomplete_evidence"
    for day in days[40:]:
        rd.write_day(pipe.live_data, day)
    fresh = run(pipe, now, days, 80)
    assert fresh["status"] == "revert" and fresh["trial"] == 2
    assert fresh["alpha"] < .05 / (39 * 2 * 2)
    assert not audit.review(pipe.root, loop, LoopSummary())  # No corresponding actual paper sessions.


def test_unmatched_real_fills_corrupt_sources_and_open_exposure_never_authorize_reversion(tmp_path):
    pipe, loop, now, days, _ = setup(tmp_path)
    report = run(pipe, now, days, 40)
    assert report["status"] == "revert"
    ledger = loop.performance_store.data
    summary = LoopSummary()
    for name in ("_pending_entry", "_opening_pick", "_pending_limit", "_pending_exits",
                 "_account_recovery_required", "_filled_exits_pending_reconcile", "_cancel_requested", "exit_plans"):
        original = getattr(loop, name)
        setattr(loop, name, True)
        assert not audit.review(pipe.root, loop, summary)
        setattr(loop, name, original)
    for name in ("paused", "submission_uncertain", "allocation", "active", "orders"):
        original = ledger.get(name)
        ledger[name] = True
        assert not audit.review(pipe.root, loop, summary)
        ledger[name] = original
    order = loop.broker.submit_order("OTHER", OrderSide.BUY, 1, OrderType.MARKET)
    assert not audit.review(pipe.root, loop, summary)
    loop.broker.cancel_order(order.order_id)
    final = now[0]
    for elapsed in (-1, 3, 9, 24):
        now[0] = final + timedelta(hours=elapsed)
        assert not audit.review(pipe.root, loop, summary)
    now[0] = final
    for name, value in (("symbol", "NO"), ("fallback", True), ("direction", "short"),
                        ("entry_quantity", 8), ("strategy", "legacy"), ("realized_pnl_usd", "-30"),
                        ("promotion_eligible", False)):
        row = ledger["trades"][0]
        original = row.copy()
        row[name] = value
        assert not audit.review(pipe.root, loop, summary)
        ledger["trades"][0] = original
    for name, value in (("identity", "bad"), ("trial", 2), ("evidence", "tampered"), ("tail", .6)):
        write_json(pipe.root/"continuity"/"report.json", dict(report, **{name: value}))
        assert not audit.review(pipe.root, loop, summary)
    write_json(pipe.root/"continuity"/"report.json", report)
    rd.write_day(pipe.live_data, days[1], price=20.)
    assert not audit.review(pipe.root, loop, summary)
    assert run(pipe, now, days, 40)["status"] == "incomplete_evidence"
    assert not summary.events
    assert loop._base_config != BASE


def test_locked_results_never_replayed_after_evidence_changes(tmp_path):
    pipe, loop, now, days, calls = setup(tmp_path)
    report = run(pipe, now, days, 40)
    folder = pipe.root/"continuity"/report["identity"][:20]
    path = folder/"000001.json"
    bad = read_json(path)
    bad["baseline"]["logger_evidence"]["rows"][0]["net_pnl"] = 200
    write_json(path, bad)
    with pytest.raises(ValueError, match="changed comparison window"):
        audit.review(pipe.root, loop, LoopSummary())
    assert run(pipe, now, days, 40)["status"] == "error"
    assert len(calls) == 4 and read_json(path) == bad


def test_trusted_guard_blocks_promotion_read_but_never_bot_polling(tmp_path):
    loop = MonitorLoop(PaperBroker(1000), BASE, performance_store=EquityPerformanceStore(tmp_path/"ledger.json", "test"))
    loop._maintenance_block_promotion = True
    (tmp_path/"promotion.json").write_text("incomplete")
    ctl = ExecutionController(tmp_path)
    ctl.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    loop._maintenance_block_promotion = False
    with pytest.raises(ValueError):
        ctl.tick(loop, LoopSummary())


def test_retained_predecessors_restore_the_chain_and_restart_fresh_audits():
    from god_help_tradebot.research import _retain_predecessor, _confirmed_predecessor
    refs = dict(rejected=[])
    prior = None
    for i in range(1, 5):
        old = replace(BASE, main_ranking=i-1 if i < 4 else 0)
        current = replace(BASE, main_ranking=i if i < 3 else (0 if i == 3 else 2))
        active = dict(version=str(i), parameters=research_parameters(current),
                      previous=research_parameters(old), monitor=dict(offset=i), confirmed=True)
        if prior:
            active["prior_active"] = _retain_predecessor(refs, prior)
        prior = active
    for i in (3, 2, 1):
        prior = _confirmed_predecessor(prior, refs)
        assert prior["version"] == str(i) and "monitor" not in prior
    assert _confirmed_predecessor(prior, refs) is None
    assert all("prior_active" not in r and "monitor" not in r for r in refs["confirmed_versions"].values())


def test_unconfirmed_or_unapproved_rules_cannot_be_evaluated(tmp_path):
    pipe, loop, now, days, calls = setup(tmp_path, write=False)
    plan_path = pipe.root/"continuity"/"plan.json"
    plan = read_json(plan_path)
    write_json(plan_path, dict(plan, previous=dict(plan["previous"], position_pct_of_account=.2)))
    assert run(pipe, now, days, 40)["status"] == "error"
    assert not calls
    audit.review(pipe.root, loop, LoopSummary())
    assert read_json(plan_path) == plan
    changed = loop.performance_store.data["execution_refinements"]["active"]["monitor"]
    changed["offset"] += 1
    with pytest.raises(ValueError, match="changed confirmation"):
        audit.review(pipe.root, loop, LoopSummary())


@pytest.mark.parametrize("defect", ["borrow_gaps", "entry_quote_gaps", "exit_quote_gaps", "review_seed_gaps",
                                     "missed_exit_windows", "truncated_exit_replay", "open_exposure"])
def test_bad_paths_in_either_arm_block_comparisons(defect):
    dates = [day.isoformat() for day in rd.trading_days(20)]
    base = replace(BASE, main_ranking=4)
    plan = dict(parameters=research_parameters(base), previous=research_parameters(BASE))
    for arm in ("baseline", "candidate"):
        part = dict(days=dates, baseline=results(dates, base, "main"), candidate=results(dates, BASE, "main"))
        part[arm][defect] = 1
        with pytest.raises(ValueError, match="incomplete replay"):
            audit._validated(part, plan, "main")



def test_real_hourly_worker_monitoring_stays_separate_from_research_permissions(tmp_path, monkeypatch):
    from god_help_tradebot import recorded_research
    pipe, loop, now, days, calls = setup(tmp_path)
    moment = now[0] = rd.after(days[39], hour=1)
    # Exercise the real lock, compaction, worker call and reporting. A control
    # fixture isolates the already separately tested new-promotion search.
    def no_search(pipeline, state, config, when, recorded):
        return pipeline.save(state, "no_supported_refinement", recorded=recorded)
    monkeypatch.setattr(recorded_research, "start", no_search)
    report = pipe.run(moment)
    assert report["status"] == "no_supported_refinement" and len(calls) == 4
    assert read_json(pipe.root/"continuity"/"report.json")["status"] == "revert"
    assert not (pipe.root/"promotion.json").exists()
    assert not (pipe.root/"rollback.json").exists()
    assert not (pipe.root/".worker-lock").exists()
    assert loop._base_config.main_ranking == 4
    audit.audit(pipe, now[0], pending=True)
    pending = read_json(pipe.root/"continuity"/"report.json")
    assert pending["status"] == "collecting" and pending["reason"] == "compaction pending"
    assert not audit.review(pipe.root, loop, LoopSummary())


def test_failed_durable_commit_and_broker_error_keep_original_strategy(tmp_path, monkeypatch):
    pipe, loop, now, days, _ = setup(tmp_path)
    assert run(pipe, now, days, 40)["status"] == "revert"
    ledger = loop.performance_store
    before = ledger.data["execution_refinements"]

    def unavailable():
        raise OSError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(loop.broker, "get_positions", unavailable)
        with pytest.raises(OSError):
            audit.review(pipe.root, loop, LoopSummary())
    with monkeypatch.context() as patch:
        patch.setattr(ledger, "save", unavailable)
        with pytest.raises(OSError):
            audit.review(pipe.root, loop, LoopSummary())
    assert ledger.data["execution_refinements"] == before and before["rejected"] == []
    assert not (pipe.root/"rollback.json").exists() and loop._base_config.main_ranking == 4
    assert audit.review(pipe.root, loop, LoopSummary())


def test_immutable_publication_fails_closed_if_two_writers_race(tmp_path):
    path = tmp_path/"frozen.json"
    audit._seal(path, {"result": 1})
    with pytest.raises(FileExistsError):
        audit._seal(path, {"result": 2})
    assert read_json(path)["result"] == 1



def test_hourly_budget_exhaustion_preserves_active_identity_and_resumes(tmp_path):
    pipe, loop, now, days, calls = setup(tmp_path)
    pipe.deadline = 0
    pending = run(pipe, now, days, 20)
    assert pending["status"] == "collecting" and pending["reason"] == "replay budget exhausted"
    assert pending["version"] == "v1" and not calls
    pipe.deadline = float("inf")
    assert run(pipe, now, days, 20)["status"] == "collecting"
    assert len(calls) == 2
