"""Exercise adaptive ranking approval and rejection on synthetic paper outcomes."""

from copy import deepcopy
from dataclasses import replace
from datetime import date

import pytest
import recorded_days as rd
from test_ranking_promotion import BASE, execution_result
from test_signal_model import samples
from test_adaptive_model import samples as daily_samples
from god_help_tradebot import adaptive_fit, adaptive_model, adaptive_runtime

from god_help_tradebot import MonitorLoop, PaperBroker, ranking_fit, ranking_runtime, signal_fit, signal_model
from god_help_tradebot.config import STRATEGY_EPOCH
from god_help_tradebot.locked_validation import _seal
from god_help_tradebot.monitor import LoopSummary
from god_help_tradebot.research import (ExecutionController, ResearchPipeline, fixed_fingerprint,
                                       read_json, valid_promotion)
from god_help_tradebot.state import EquityPerformanceStore


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("arm", [7, 8])
def test_signal_approval_handoff_restart_and_rollback(tmp_path, monkeypatch, tier, arm):
    """Only the input archive and simulated fills are substituted for this test."""
    root, data = tmp_path / "research", tmp_path / "data"
    dates = rd.trading_days(104)
    days = dates[:96]
    prior = (samples if arm == 7 else daily_samples)(60, tier)
    through = prior[-1]["day"]
    plan, methods = "a" * 64, "b" * 64
    manifest = [k * 64 for k in "123"]
    if arm == 7:
        model = signal_fit._encode(tier, signal_model.fit(prior, tier), through, plan, methods, manifest)
        assert signal_fit.valid_model(model, tier)
    else:
        manifest = [(day, f"{i:064x}") for i, day in enumerate(sorted({r["day"] for r in prior}))]
        model = adaptive_fit._encode(tier, adaptive_model.fit(prior, tier), plan, methods, manifest)
        assert adaptive_fit.valid_model(model, tier)
    assert through < days[0].isoformat()
    _seal(signal_fit._artifact(root, model), model)
    original = ranking_fit._window

    def freeze(directory, group, before):
        return model if directory == root and group == tier and through < before else ""

    def window(directory, group, before, *, signals=False):
        if not signals:
            return original(directory, group, before)
        assert group == tier and directory == root and through < before
        return root, plan, None, None, through, methods, None, manifest

    if arm == 7:
        monkeypatch.setattr(signal_fit, "freeze", freeze)
        monkeypatch.setattr(ranking_fit, "_window", window)
    else:
        monkeypatch.setattr(adaptive_fit, "freeze", freeze)
        monkeypatch.setattr(adaptive_fit, "_window",
                            lambda *args, **kwargs: (plan, methods, manifest, []))

    def evaluate(timeline, config, directory, stress, **kwargs):
        sessions = sorted({step["time"][:10] for step in timeline})
        if getattr(config, tier + "_ranking") == arm:
            text = getattr(config, tier + "_rank_model")
            assert text == model
            when = rd.at(date.fromisoformat(sessions[0]), "10:00:00")
            for side in ("long", "short"):
                # The trace below represents a real change from the first slot.
                slate = [(side, dict(regime="up", remaining=r["remaining"]))
                         for r in prior[:6] if r["side"] == side]
                if arm == 7:
                    assert ranking_runtime._winner(tier, when, arm, text, slate) == 2
                else:
                    assert adaptive_model.choose(adaptive_runtime._ready(config, tier, when)["table"], slate) == 2
        return execution_result(sessions, config, tier, arm)

    pipeline = ResearchPipeline(root, data, evaluator=evaluate)
    pipeline.initialize(BASE)
    for day in days[:72]:
        rd.write_day(data, day)
    state = pipeline.run(rd.after(days[71]))
    assert state["status"] == "awaiting_forward_shadow", state.get("reason")
    assert state["training_search"]["ranking_trials"][tier][chr(65+arm)] == "qualified"
    assert state["candidate"]["parameters"][tier + "_rank_model"] == model
    assert not (root / "promotion.json").exists()

    for day in days[72:85]:
        rd.write_day(data, day)
    assert pipeline.run(rd.after(days[84]))["status"] == "awaiting_forward_shadow"
    assert not (root / "promotion.json").exists()
    # A restarted worker must use the identical selection on genuinely newer sessions.
    pipeline = ResearchPipeline(root, data, evaluator=evaluate)
    for day in days[85:]:
        rd.write_day(data, day)
    state = pipeline.run(rd.after(days[-1]))
    assert state["status"] == "promoted", state.get("reason")
    approval = read_json(root / "promotion.json")
    assert valid_promotion(approval)
    assert approval["evidence"]["ranking_evidence"]["passed"]
    assert min(approval["evidence"]["shadow"]["days"]) > days[71].isoformat()
    assert approval["parameters"][tier + "_rank_model"] == model
    assert approval["parameters"][tier + "_ranking"] == arm
    expected = replace(BASE, **{tier + "_ranking": arm, tier + "_rank_model": model})
    assert replace(BASE, **approval["parameters"]) == expected
    assert expected.paper_mode and fixed_fingerprint(expected) == fixed_fingerprint(BASE)
    tampered = deepcopy(approval)
    tampered["evidence"]["shadow"]["candidate"]["ranking_trace"]["decisions"].clear()
    assert not valid_promotion(tampered)

    ledger_path = tmp_path / "ledger.json"

    def restart(day):
        return MonitorLoop(PaperBroker(10000), BASE, performance_store=EquityPerformanceStore(ledger_path, "paper"),
                           now_provider=lambda: rd.after(day))

    controller = ExecutionController(root)
    loop = restart(days[-1])
    # A valid approval on disk is insufficient if the source has changed.
    original_last = manifest[-1]
    manifest[-1] = "f"*64 if arm == 7 else (through, "f"*64)
    controller.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    manifest[-1] = original_last
    loop._opening_pick = object()
    controller.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    loop._opening_pick = None
    controller.tick(loop, LoopSummary())
    assert loop._base_config == expected
    active = loop.performance_store.data["execution_refinements"]["active"]
    assert active["probation"] and active["ranking_tier"] == tier

    loop = restart(dates[-1])
    controller.restore(loop)
    assert loop._base_config == expected
    ledger = loop.performance_store
    ledger.ensure_top_movers(rd.after(dates[-1]))
    losses = dates[96:]
    ledger.data["trades"] = [
        dict(trade_id=str(i), symbol="LOSS", direction="long", strategy=STRATEGY_EPOCH,
             daily_peak=True, fallback=tier == "fallback", exit_trigger="closing_minute",
             opened_at=rd.at(day, "10:00:00").isoformat(), entry_quantity=10, exit_quantity=10,
             entry_notional="100", exit_notional="99", realized_pnl_usd="-1", outcome="loss")
        for i, day in enumerate(losses)]
    if tier == "main":
        ledger.data["top_movers"]["results"] = {
            str(i): {"status": "graded", "on_list": True, "top3": False} for i in range(len(losses))}
    controller.tick(loop, LoopSummary())
    assert loop._base_config == BASE
    assert read_json(root / "rollback.json")["ranking_tier"] == tier
    # A restart must not re-apply the same rejected version.
    loop = restart(dates[-1])
    controller.restore(loop)
    controller.tick(loop, LoopSummary())
    refinements = loop.performance_store.data["execution_refinements"]
    assert refinements["active"] is None and refinements["rejected"] == [approval["version"]]
    assert loop._base_config == BASE
