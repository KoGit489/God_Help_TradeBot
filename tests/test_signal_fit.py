"""Build real, sealed candidate journals from synthetic main and fallback scans."""
from dataclasses import replace
from datetime import date, timedelta
import json

import pytest
import recorded_days as rd
from test_finalists import FIRST, SECOND, THIRD, NOW, at, rows
from test_ranking_fit import publish
from test_ranking_runtime import opening, fallbacks, config, monitor
from test_fallback import at as clock
from test_signal_model import samples

from god_help_tradebot import ranking_fit, ranking_policy, ranking_runtime, signal_features, signal_fit, signal_model
from god_help_tradebot.finalist_models import FEATURES
from god_help_tradebot.monitor import LoopSummary


def _data(root, tier, dates):
    data = root / "data"
    publish(root, data, NOW, {})
    roster = rows(dates) + rows(dates, "short")
    for day in dates:
        dt = date.fromisoformat(day)
        start = rd.at(dt, "09:30:00" if tier == "main" else "10:00:00")
        observed = start - timedelta(seconds=2)
        picks = []
        for row in (r for r in roster if r["day"] == day):
            rank, side = row["rank"], row["side"]
            row["symbol"] += side[0].upper()
            price, radius = 10., (.9, .02, .75)[rank - 1]
            if tier == "main":
                row["time"] = (start + timedelta(seconds=15)).isoformat()
                snap = rd.snapshot_row(row["symbol"], price, 100000, dt)
                snap.update(day_high=price + radius, day_low=price - radius,
                            change_percent=(1 if side == "long" else -1) * (10 if rank == 2 else -10))
                picks.append(dict(symbol=row["symbol"], rank=len(picks)+1, snapshot=snap, main=True,
                                  side=side, time=start.isoformat(), observed_at=observed.isoformat(),
                                  promotion_eligible=False, reach_ready=True, delayed=False))
            else:
                ev = dict(active=True, prior_session_range=15., side_rank=rank, matched_volume=1.,
                          sampled_high=price + radius, sampled_low=price - radius,
                          trend=(1 if side == "long" else -1) * (1 if rank == 2 else -1))
                raw = dict(symbol=row["symbol"], score=1/rank, side=side, evidence=ev, strategy="breakout",
                           signal_price=price, signal_low=price-radius, signal_high=price+radius,
                           signal_volume=100000, scan_spread_pct=.1)
                picks.append(raw)
                fields = signal_features.fallback_raw(raw, start)
                row.update({k: fields[k] for k in FEATURES})
        if tier == "fallback":
            picks = [dict(picks=picks, time=start.isoformat(), observed_at=observed.isoformat(), post_entry=False,
                          promotion_eligible=False, delayed=False, source="webull_sandbox_scan")]
        rd.write_lines(data / ("shadow" if tier == "main" else "fallback"), dt, picks)
    return roster


def _publish(root, tier, roster, day):
    data = root / "data"
    summary = publish(root, data, at(day), {tier: roster})
    study = summary["signal_learning"] = signal_fit.capture(root, data, summary["finalist_research"])
    (root / "shadow" / "summary.json").write_text(json.dumps(summary))
    return study[tier]


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_genuine_input_freeze_and_offline_handoff(tmp_path, tier):
    roster = _data(tmp_path, tier, FIRST + SECOND)
    study = _publish(tmp_path, tier, roster, SECOND[-1])
    assert study["status"] == "collecting"
    assert len(study["blocks"]) == 2 and not study["promotion_eligible"]
    assert len(study["latest"]) == 6
    assert all(side["days"] == 40 and side["passed"] for side in study["diagnostics"]["sides"].values())
    assert not signal_fit.freeze(tmp_path, tier, SECOND[-1])
    cutoff = THIRD[0]
    text = signal_fit.freeze(tmp_path, tier, cutoff)
    assert signal_fit.valid_model(text, tier)
    assert signal_fit.bound(tmp_path, text, tier, cutoff, 7)
    assert not signal_fit.bound(tmp_path, text, tier, SECOND[-1], 7)
    assert not signal_fit.valid_model(text, "fallback" if tier == "main" else "main")
    assert not ranking_fit.valid_model(text, tier, 6)
    assert ranking_fit.valid_model(text, tier, 7)
    original = {k: getattr(config(tier, 0), k) for k in ranking_policy.KEYS}
    values = next(p for t, arm, p in ranking_policy.variants(tmp_path, original, cutoff)
                  if t == tier and arm == "H")
    assert values[tier + "_rank_model"] == text and ranking_policy.valid(values)
    assert ranking_policy.bound(tmp_path, original, values, cutoff, offline=True)
    # First adoption needs a worker artifact, even if a model can be perfectly reconstructed.
    artifact = signal_fit._artifact(tmp_path, text)
    artifact.write_text("{}")
    assert not ranking_policy.bound(tmp_path, original, values, cutoff)
    assert not signal_fit.freeze(tmp_path, tier, cutoff)


def test_source_change_on_new_field_cannot_silently_relabel_history(tmp_path):
    roster = _data(tmp_path, "fallback", FIRST[:1])
    study = _publish(tmp_path, "fallback", roster, FIRST[0])
    assert not study["blocks"] and study["diagnostics"]["sides"]["long"]["days"] == 1
    path = tmp_path / "data" / "fallback" / (FIRST[0] + ".jsonl")
    receipt = json.loads(path.read_text())
    # Original nomination time, not the later logging clock, supplies the signal.
    actual = next(r for r in study["latest"] if r["side"] == "long" and r["rank"] == 2)
    fields = signal_features.fallback_raw(receipt["picks"][1], rd.at(date.fromisoformat(FIRST[0]), "09:59:58"))
    assert actual["remaining"] == fields["remaining"] != roster[1]["remaining"]
    receipt["picks"][0]["evidence"]["relative_volume"] = 10.
    path.write_text(json.dumps(receipt) + "\n")
    assert _publish(tmp_path, "fallback", roster, FIRST[0])["status"] == "source_changed"


@pytest.mark.parametrize("defect", ["delayed", "post_entry", "future", "different_symbol", "incorrect_rank", "synthetic",
                                     "future_input", "delayed_input", "unverified_pick"])
def test_only_original_independent_pre_entry_scans_qualify(tmp_path, defect):
    roster = _data(tmp_path, "fallback", FIRST[:1])
    path = tmp_path / "data" / "fallback" / (FIRST[0] + ".jsonl")
    receipt = json.loads(path.read_text())
    if defect == "future":
        receipt["observed_at"] = rd.at(date.fromisoformat(FIRST[0]), "10:01:00").isoformat()
    elif defect == "different_symbol":
        receipt["picks"][0]["symbol"] = "OTHER"
    elif defect == "incorrect_rank":
        receipt["picks"][0]["evidence"]["side_rank"] = 2
    elif defect == "future_input":
        receipt["picks"][0]["evidence"]["available_at"] = receipt["time"]
    elif defect == "delayed_input":
        receipt["picks"][0]["evidence"]["delay_minutes"] = 15
    elif defect == "unverified_pick":
        receipt["picks"][0]["inferred"] = True
    else:
        receipt[defect] = True
    path.write_text(json.dumps(receipt) + "\n")
    assert _publish(tmp_path, "fallback", roster, FIRST[0])["status"] == "invalid"


def model(tier, count=40, through="2025-04-01"):
    table = signal_model.fit(samples(count, tier), tier)
    return signal_fit._encode(tier, table, through, "a"*64, "b"*64, ["c"*64, "d"*64, "e"*64][:count//20])


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_refresh_is_a_separate_candidate_with_strictly_extending_evidence(tier):
    key = tier + "_rank_model"
    old = {k: getattr(config(tier, 7), k) for k in ranking_policy.KEYS}
    old[key] = model(tier)
    more = {**old, key: model(tier, 60, "2025-05-01")}
    assert ranking_policy.change(old, more) == tier
    for changed in (old, {**more, "selection_profile": 1}, {**more, key: model(tier, 60)}):
        with pytest.raises(ValueError):
            ranking_policy.change(more if changed == old else old, changed)
    assert not signal_fit.valid_model(more[key].replace("2025-05-01", "2025-05-02"), tier)


@pytest.mark.parametrize("side", ["long", "short"])
def test_runtime_scoring_direction_time_and_protection(side):
    ranked = opening(side)
    work = list(ranked)
    profile = replace(config("main", 7), main_rank_model=model("main"))
    expected = 2 if side == "long" else 0
    assert ranking_runtime.main_choice(work, ranked, lambda _: 0, profile, clock(-3)) == work[expected]
    assert ranking_runtime.main_choice(work, ranked, lambda k: k == work[0], profile, clock(-3)) is None
    late = replace(profile, main_rank_model=model("main", through=clock(0).date().isoformat()))
    assert ranking_runtime.main_choice(work, ranked, lambda _: 0, late, clock(0)) is None
    viable = [(p.score, p) for p in fallbacks(side)]
    profile = replace(config("fallback", 7), fallback_rank_model=model("fallback"))
    assert ranking_runtime.fallback_choice(viable, profile, clock(15)) == viable[expected]
    viable[2] = (.99, replace(viable[2][1], strategy="participation"))
    assert ranking_runtime.fallback_choice(viable, profile, clock(15)) is None


def test_choice_explains_only_a_ranker_used_for_the_final_pick(tmp_path):
    loop = monitor(tmp_path, "fallback", 7)
    loop.config = replace(loop.config, fallback_rank_model=model("fallback"))
    picks = fallbacks("long")
    winner, _ = loop._select_session_fallback(picks, LoopSummary())
    signals = loop._entry_signals
    assert signals["symbol"] == winner.candidate.snapshot.symbol == "CC"
    explanation = signals["explanation"]
    assert explanation["score"] == pytest.approx(explanation["baseline"] + sum(explanation["contributions"].values()))
    loop._select_session_fallback(picks[:1], LoopSummary())
    assert not loop._entry_signals["ranking_preferred"] and "explanation" not in loop._entry_signals


def test_one_session_review_reaches_only_affected_loggers():
    from unittest.mock import Mock
    from god_help_tradebot.runner import _log_rolling_reviews
    from god_help_tradebot.rolling_reviews import summarize_rows
    from test_rolling_reviews import row

    logs = {name: Mock() for name in ("win", "top_mover", "top3", "fallback")}
    loss = dict(row(date(2026, 12, 21), False), main=False)
    one = summarize_rows([loss])
    _log_rolling_reviews(logs, None, one)
    _log_rolling_reviews(logs, one, summarize_rows([loss]))
    assert [logger.info.call_count for logger in logs.values()] == [1, 0, 0, 1]
    main = row(date(2026, 12, 22), True)
    pending = summarize_rows([loss, dict(main, board_status="pending")])
    _log_rolling_reviews(logs, one, pending)
    _log_rolling_reviews(logs, pending, summarize_rows([loss, main]))
    assert [logger.info.call_count for logger in logs.values()] == [2, 2, 2, 1]


def test_incomplete_direction_not_salvaged_or_silently_counted(tmp_path):
    roster = _data(tmp_path, "fallback", FIRST[:1])
    roster[0].update(outcome="unmeasured", net_return=None, gave_back=None)
    study = _publish(tmp_path, "fallback", roster, FIRST[0])
    assert study["coverage"]["long"] == dict(incomplete=1, measured=0, no_roster=0)
    assert study["coverage"]["short"]["measured"] == 1
    assert study["diagnostics"]["sides"]["long"]["days"] == 0
    assert [r["side"] for r in study["latest"]] == ["short"] * 3


def test_signal_trace_joins_only_the_replayed_selection(tmp_path):
    from god_help_tradebot.research import ResearchPipeline
    from test_joint_research import complete_recording

    day = date(2026, 12, 9)
    data = complete_recording(tmp_path, day)
    path = data / f"{day}.jsonl"
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    for event in lines:
        if event.get("decision_trace"):
            event["decision_trace"]["entry_signals"] = {"symbol": "FUTURE"}
    rd.write_lines(data, day, lines)
    strategy = config("main", 0)
    pipeline = ResearchPipeline(tmp_path/"research", data)
    pipeline.initialize(strategy)
    pipeline.store.refresh(date(2026, 12, 10))
    report = pipeline.replay_window([day.isoformat()], strategy)
    assert not report["errors"]
    trace, = report["entry_signals"]
    assert trace["symbol"] == report["first_entries"][day.isoformat()]["symbol"] != "FUTURE"
    assert trace["tier"] == "main" and trace["ranking"] == "A" and not trace["ranking_preferred"]
    assert "explanation" not in trace and "realized_target" in trace and "net_positive" in trace
    assert set(trace["fields"]) == {*signal_features.FIELDS, "regime"}
