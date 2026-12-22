"""Prove the real recorded pipeline, handoff, restart and rollback with controlled execution outcomes."""
from copy import deepcopy
from dataclasses import replace

import pytest
import recorded_days as rd
from test_joint_research import metric
from test_ranking_fit import series

from god_help_tradebot import MonitorLoop, PaperBroker, ranking_policy as policy
from god_help_tradebot.config import BotConfig, STRATEGY_EPOCH, regular_session_strategy
from god_help_tradebot.logger_evidence import summarize, main_by_side
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.research import (RECORDED_GATES, STRESS_SCENARIOS, _BudgetExceeded,
                                       ResearchPipeline, ExecutionController, read_json, write_json,
                                       valid_promotion, compatible_parameters, research_parameters, fixed_fingerprint)
from god_help_tradebot.state import EquityPerformanceStore

BASE = regular_session_strategy(BotConfig())


def execution_result(days, config, tier, winner):
    """Only the named ranking improves; use one full execution per date."""
    arm = getattr(config, tier + "_ranking")
    result = metric(days, 10., "BASE")
    decisions = []
    rows = result["logger_evidence"]["rows"]
    # Disjoint symbols on switched days, both directions represented in both tiers.
    for i, row in enumerate(rows):
        main = i % 4 < 2
        trial = main == (tier == "main")
        pick = arm == winner and trial
        symbol = ("NEW" if pick else "OLD") + row["day"].replace("-", "")
        hit = pick or not trial or i % 8 in (5, 7)
        row.update(main=main, symbol=symbol, realized_target=hit, net_pnl=20. if pick else 10.)
        if main:
            row.update(target=hit)
        else:
            row.pop("target")
            row.pop("stopped")
            row.update(on_list=None, top3=None, profile="fallback_reversal",
                       exit_trigger="take_profit_order" if hit else "closing_minute")
        if not hit:
            row.update(closing_minute_fill=True, entry_dollars=1000.)
        result["by_day"][row["day"]]["net_pnl"] = row["net_pnl"]
        if pick:
            decisions.append((row["day"], tier, arm, symbol, "OLD" + row["day"].replace("-", "")))
    n = sum(r["main"] for r in rows)
    hits = sum(r["main"] and r["target"] for r in rows)
    result["logger_evidence"].update(summarize(rows))
    result.update(main_by_side=main_by_side(rows), net_pnl=sum(r["net_pnl"] for r in rows),
                  main_trades=n, fallback_trades=len(days)-n, target_rate=hits/n if n else None, target_exits=hits,
                  realized_targets=hits, realized_target_rate=hits/n if n else None,
                  ranking_trace=policy.trace(config, decisions))
    return result


@pytest.mark.parametrize("tier,arm", [("main", 4), ("fallback", 6)])
def test_automated_paper_ranking_full_lifecycle(tmp_path, tier, arm):
    data, root = tmp_path / "data", tmp_path / "research"
    if arm == 6:
        series(root, data, tier)
    days = rd.trading_days(96)
    for day in days[:72]:
        rd.write_day(data, day)

    def evaluator(timeline, config, directory, stress, **kw):
        dates = sorted({s["time"][:10] for s in timeline})
        return execution_result(dates, config, tier, arm)

    pipeline = ResearchPipeline(root, data, evaluator=evaluator)
    pipeline.initialize(BASE)
    state = pipeline.run(rd.after(days[71]))
    assert state["status"] == "awaiting_forward_shadow", state.get("reason")
    assert state["ranking_tier"] == tier
    assert state["training_search"]["ranking_trials"][tier]["ABCDEFG"[arm]] == "qualified"
    assert not (root/"promotion.json").exists()
    for day in days[72:85]:
        rd.write_day(data, day)
    assert pipeline.run(rd.after(days[84]))["status"] == "awaiting_forward_shadow"
    for day in days[85:]:
        rd.write_day(data, day)
    done = pipeline.run(rd.after(days[-1]))
    assert done["status"] == "promoted", done.get("reason")
    approval = read_json(root/"promotion.json")
    assert valid_promotion(approval)
    assert approval["evidence"]["ranking_evidence"]["passed"]
    assert len(approval["evidence"]["shadow"]["days"]) >= 18
    assert approval["parameters"][tier + "_ranking"] == arm
    for damage in ("evidence", "trace", "wrong_fill", "clock", "arm", "source"):
        bad = deepcopy(approval)
        proof = bad["evidence"]
        if damage == "evidence":
            proof["ranking_evidence"]["gained"] += 1
        elif damage == "trace":
            proof["walk_forward"][0]["candidate"]["ranking_trace"]["decisions"].clear()
        elif damage == "wrong_fill":
            switch = proof["walk_forward"][0]["candidate"]["ranking_trace"]["decisions"][0]
            switch[3], switch[4] = switch[4], switch[3]
        elif damage == "clock":
            bad["selected_at"] = bad["promoted_at"]
        elif damage == "arm":
            bad["parameters"][tier + "_ranking"] = 2
        else:
            proof["shadow"]["candidate"]["promotion_eligible"] = False
        assert not valid_promotion(bad), damage

    path = tmp_path/"ledger.json"
    def running():
        return MonitorLoop(PaperBroker(10000), BASE, performance_store=EquityPerformanceStore(path, "paper"),
                           now_provider=lambda: rd.after(days[-1]))
    loop = running()
    controller = ExecutionController(root)
    loop._pending_limit = True
    controller.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    loop._pending_limit = None
    if arm == 6:
        original = read_json(root/"shadow"/"summary.json")
        broken = deepcopy(original)
        broken["finalist_research"]["forward"][tier]["status"] = "source_changed"
        write_json(root/"shadow"/"summary.json", broken)
        controller.tick(loop, LoopSummary())
        assert loop._base_config == BASE
        write_json(root/"shadow"/"summary.json", original)
    controller.tick(loop, LoopSummary())
    expected = replace(BASE, **approval["parameters"])
    assert loop._base_config == expected and expected != BASE
    assert fixed_fingerprint(expected) == fixed_fingerprint(BASE)
    loop = running()
    controller.restore(loop)
    assert loop._base_config == expected
    ledger = loop.performance_store
    ledger.ensure_top_movers(rd.after(days[-1]))
    ledger.data["trades"] = [
        dict(trade_id=str(i), symbol="TEST", direction="long", strategy=STRATEGY_EPOCH, daily_peak=True,
             opened_at=rd.at(days[-1], "09:30:00").isoformat(), entry_quantity=10, exit_quantity=10,
             entry_notional="100", realized_pnl_usd="-1", outcome="loss")
        for i in range(8)]
    ledger.data["top_movers"]["results"] = {str(i): {"on_list": True, "top3": False} for i in range(8)}
    controller.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    assert read_json(root/"rollback.json")["ranking_tier"] == tier
    controller.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    assert ledger.data["execution_refinements"]["rejected"] == [approval["version"]]


def test_original_order_can_return_only_when_the_incumbent_switch_matches_its_own_fill():
    days = ["2026-12-16", "2026-12-17"]
    active = replace(BASE, main_ranking=4)
    part = dict(baseline=execution_result(days, active, "main", 4),
                candidate=execution_result(days, BASE, "main", 4))
    args = ("main", research_parameters(active), research_parameters(BASE), part)
    assert policy.traced(*args, required=True)
    switch = part["baseline"]["ranking_trace"]["decisions"][0]
    switch[3], switch[4] = switch[4], switch[3]
    assert not policy.traced(*args, required=True)


def test_first_run_budget_stop_preserves_frozen_selection_and_holdout_across_restart(tmp_path):
    root, data = tmp_path / "research", tmp_path / "data"
    days = rd.trading_days(74)
    for day in days[:-2]:
        rd.write_day(data, day)

    def evaluator(timeline, config, directory, stress, **kw):
        if interrupt and pipeline.activity.startswith("stress scenario 2 "):
            raise _BudgetExceeded()
        dates = sorted({step["time"][:10] for step in timeline})
        return execution_result(dates, config, "main", 4)

    interrupt = True
    pipeline = ResearchPipeline(root, data, evaluator=evaluator)
    pipeline.initialize(BASE)
    assert pipeline.run(rd.after(days[-3]))["status"] == "blocked_replay_budget"
    saved = read_json(root / "state.json")
    assert saved["stage"] == "validating_stress" and len(saved["stress"]) == 1
    assert saved["ranking_tier"] == "main"
    assert saved["tested_through"] == days[-3].isoformat()
    assert not (root / "promotion.json").exists()

    # A later recording belongs to forward shadow, never to a reselected holdout.
    for day in days[-2:]:
        rd.write_day(data, day)
    interrupt = False
    pipeline = ResearchPipeline(root, data, evaluator=evaluator)
    resumed = pipeline.run(rd.after(days[-1]))
    assert resumed["status"] == "awaiting_forward_shadow"
    assert resumed["candidate"] == saved["candidate"]
    assert resumed["window"] == saved["window"]
    assert len(resumed["stress"]) == len(STRESS_SCENARIOS)
    assert resumed["shadow"]["last_day"] == days[-1].isoformat()


def test_cache_retains_a_full_shadow_and_lab_pass_but_drops_older_windows(tmp_path):
    pipeline = ResearchPipeline(tmp_path / "research", tmp_path / "data")
    count = 2 * RECORDED_GATES["max_shadow_days"] + 1 + len(STRESS_SCENARIOS)
    for index in range(count + 1):
        pipeline.cache.put(str(index), f"window:{index}", {"trades": index})
    pipeline.prune_cache()
    reopened = ResearchPipeline(pipeline.root, pipeline.live_data)
    assert reopened.cache.get("0") is None
    for index in range(1, count + 1):
        assert reopened.cache.get(str(index)) == {"trades": index}


def test_search_is_bounded_and_single_change_only(tmp_path):
    old = research_parameters(BASE)
    options = list(policy.variants(tmp_path, old, "2026-01-01"))
    assert len(options) == 16
    for tier, arm, params in options:
        if arm in "DFGHI":
            assert params is None
        else:
            assert compatible_parameters(BASE, params) and policy.change(old, params) == tier
    prior = dict(old, main_ranking=2)
    assert any(arm == "A" and values == old for t, arm, values in policy.variants(tmp_path, prior, "2026-01-01"))
    for change in (dict(main_ranking=1, fallback_ranking=2), dict(main_ranking=4, confirmation_profile=1)):
        with pytest.raises(ValueError):
            policy.change(old, dict(old, **change))
    for bad in (True, -1, 7, 1.5, "A", None, 3, 5, 6):
        assert not compatible_parameters(BASE, dict(old, main_ranking=bad))
    with pytest.raises(ValueError):
        replace(BASE, fallback_ranking=1, paper_mode=False)
