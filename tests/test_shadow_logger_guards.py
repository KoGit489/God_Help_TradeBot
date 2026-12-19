"""Independent hypothetical paths must never create live logger votes or extra sessions."""

import copy

import pytest
import recorded_days as rd
from test_joint_research import board, metric

from god_help_tradebot.config import BotConfig, STRATEGY_EPOCH, regular_session_strategy
from god_help_tradebot.logger_evidence import (
    live_logger_evidence, logger_evidence, logger_targets, summarize,
)
from god_help_tradebot.recorded_research import directional_evidence, paired_count
from god_help_tradebot.research import ResearchPipeline, acceptable, read_json, valid_promotion
from god_help_tradebot.topmovers import next_trading_day


def test_four_logger_cohorts_follow_the_real_trade_and_direction(tmp_path):
    trades = []
    results = {}
    for i, day in enumerate(rd.trading_days(10)):
        archive = board(tmp_path, day)
        short = i % 2 == 1
        pnl = 30 if i < 5 else -1 if i == 5 else 3
        trades.append(dict(
            strategy=STRATEGY_EPOCH, opened_at=rd.at(day, "09:30:00").isoformat(),
            trade_id=str(i), symbol="DOWN" if short else "TEST", direction="short" if short else "long",
            entry_quantity=10, exit_quantity=10, entry_notional="100", exit_notional=str(100 - pnl if short else 100 + pnl),
            outcome="loss" if i == 5 else "win", fallback=i >= 5, realized_pnl_usd=str(pnl),
        ))
        if i < 5:
            results[str(i)] = dict(on_list=True, top3=True)
    observed = logger_evidence(trades, archive)
    live = live_logger_evidence(trades, results)
    assert logger_targets(observed) and logger_targets(live)
    assert live["metrics"] == observed["metrics"]
    assert live["metrics"]["win_rate"]["samples"] == 10
    assert live["metrics"]["list"]["samples"] == live["metrics"]["top3"]["samples"] == 5
    assert live["metrics"]["win_rate"]["hits"] == 9
    fallback = live["metrics"]["fallback"]
    assert fallback["hits"] == 4 and fallback["samples"] == 5
    assert fallback["batch_net"] == [10.5] and fallback["expectancy"] == 2.1

    trades[0]["promotion_eligible"] = False
    for evidence in (logger_evidence(trades, archive), live_logger_evidence(trades, results)):
        assert evidence["metrics"] == live["metrics"]
        assert not logger_targets(evidence)


def test_same_day_alternatives_cannot_satisfy_paired_or_directional_requirements():
    days = [d.isoformat() for d in rd.trading_days(10)]
    part = dict(baseline=metric(days), candidate=metric(days, 2))
    assert not directional_evidence([part, part])["sufficient"]
    for arm in part.values():
        arm["by_day"][days[0]]["trades"] = 20
    assert paired_count(part["baseline"], part["candidate"], selection=True) == 9


@pytest.mark.parametrize("kind", ["result", "evidence", "row", "inconsistent_wins"])
def test_diagnostic_markers_and_inconsistent_wins_block_joint_search(kind):
    days = [d.isoformat() for d in rd.trading_days(10)]
    base, candidate = metric(days), metric(days, 2)
    evidence = candidate["logger_evidence"]
    if kind == "inconsistent_wins":
        candidate["win_rate"] = base["win_rate"] = .90
    else:
        target = {"result": candidate, "evidence": evidence, "row": evidence["rows"][0]}[kind]
        target["promotion_eligible"] = False
    assert not acceptable(base, candidate, 10, logger_targets=True)


def test_persisted_promotion_cannot_substitute_training_days_or_reshuffle_logger_batches(tmp_path):
    days = rd.trading_days(89)
    data, root = tmp_path / "data", tmp_path / "research"
    for day in days[:68]:
        rd.write_day(data, day)

    def replay(timeline, config, *args, **kwargs):
        days_seen = sorted({step["time"][:10] for step in timeline})
        return metric(days_seen, 2 if config.selection_profile == 2 else 1, include_fallback=True)

    pipeline = ResearchPipeline(root, data, evaluator=replay)
    pipeline.initialize(regular_session_strategy(BotConfig()))
    assert pipeline.run(rd.after(days[67]))["status"] == "awaiting_forward_shadow"
    for day in days[68:]:
        rd.write_day(data, day)
    assert pipeline.run(rd.after(days[-1]))["status"] == "promoted"
    p = read_json(root / "promotion.json")
    assert valid_promotion(p)
    trial = copy.deepcopy(p)
    trial["evidence"]["stress"][0].update(trial["training"])
    assert not valid_promotion(trial)
    trial = copy.deepcopy(p)
    evidence = trial["training"]["candidate"]["logger_evidence"]
    evidence["rows"][0], evidence["rows"][5] = evidence["rows"][5], evidence["rows"][0]
    evidence.update(summarize(evidence["rows"]))
    assert not valid_promotion(trial)
    trial = copy.deepcopy(p)
    trial["evidence"]["shadow"]["promotion_eligible"] = False
    assert not valid_promotion(trial)
    # An extra day after the earliest sufficient prefix cannot be added to a persisted test.
    trial = copy.deepcopy(p)
    shadow = trial["evidence"]["shadow"]
    extra = next_trading_day(days[-1]).isoformat()
    assert extra > shadow["days"][-1]
    shadow["days"].append(extra)
    for arm in ("baseline", "candidate"):
        shadow[arm]["by_day"][extra] = {"trades": 0, "net_pnl": 0.0}
    assert not valid_promotion(trial)
