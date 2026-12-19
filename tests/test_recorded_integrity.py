"""Bounded scan clocks, actual execution clocks and current replay inventory."""

from datetime import date, timedelta

import pytest
import recorded_days as rd

from god_help_tradebot.backtest import _RecordedMonitor, run_research_backtest
from god_help_tradebot.config import STRATEGY_EPOCH, BotConfig, regular_session_strategy
from god_help_tradebot.recorded_history import RecordedStore, decision_timeline
from god_help_tradebot.research import ResearchPipeline
from god_help_tradebot.selection_signals import SELECTION_RULES, window


DAY = date(2026, 12, 9)
CONFIG = regular_session_strategy(BotConfig())


def _comparison(clock="09:19:59"):
    observed = rd.at(DAY, clock)
    rows = rd.raw_day_lines(DAY, chains=(clock,))[:3]
    rows[0]["snapshots"][0].update(same_time_relative_volume=2.3, selection_history_days=4,
                                   selection_asof=window(observed)[1].isoformat(), selection_rules=SELECTION_RULES)
    rows[-1]["selection_checks"] = {"TEST": "up"}
    return rows


def test_m5_boundary_in_one_comparison_keeps_original_ranking_and_later_order_clock(tmp_path, monkeypatch):
    rows = _comparison()
    raw = tmp_path / "data"
    rd.write_lines(raw, DAY, rows)
    store = RecordedStore(tmp_path / "research", raw)
    store.refresh(rd.after(DAY).date())
    step, = store.steps(DAY.isoformat())
    assert [step] == list(decision_timeline(rows))
    assert step["roster_observed_at"] == rows[0]["time"]
    assert step["time"] == rows[-1]["time"] == step["quotes"][0]["asof"]
    assert "invalid_entry_snapshots" not in step
    consulted = []
    original = _RecordedMonitor._select_candidate

    def inspect(self, snapshots, summary):
        consulted.append((snapshots[0].same_time_relative_volume, self._now().isoformat()))
        return original(self, snapshots, summary)

    monkeypatch.setattr(_RecordedMonitor, "_select_candidate", inspect)
    result = run_research_backtest([step], CONFIG, tmp_path / "replay", recorded=True)
    assert not result["missing_signals"] and not result["errors"] and not result["order_attempts"]
    assert consulted == [(2.3, rows[-1]["time"])]


@pytest.mark.parametrize("bad_time", ["09:20:02", "09:18:00", "09:29:59", "09:19:59", "bad"])
def test_recorded_clock_cannot_authorize_future_stale_or_ungrouped_data(tmp_path, bad_time):
    step, = decision_timeline(_comparison())
    if bad_time == "09:29:59":
        step["time"] = rd.at(DAY, "09:30:01").isoformat()
    if bad_time == "09:19:59":
        del step["selection_checks"]
    step["roster_observed_at"] = rd.at(DAY, bad_time).isoformat() if bad_time != "bad" else "bad"
    with pytest.raises(ValueError, match="roster observation"):
        run_research_backtest([step], CONFIG, tmp_path, recorded=True)


@pytest.mark.parametrize("offset", [-5, 5])
def test_same_chain_does_not_allow_a_signal_stale_or_future_at_discovery(offset):
    rows = _comparison()
    rows[0]["snapshots"][0]["selection_asof"] = (rd.at(DAY, "09:15:00") + timedelta(minutes=offset)).isoformat()
    step, = decision_timeline(rows)
    assert step["invalid_entry_snapshots"] == 1 and not step["snapshots"]


def test_premarket_scan_cannot_become_an_opening_decision_by_grouping(tmp_path):
    rows = _comparison("09:29:59")
    rd.write_lines(tmp_path / "data", DAY, rows)
    store = RecordedStore(tmp_path / "research", tmp_path / "data")
    inventory = store.refresh(rd.after(DAY).date())
    assert inventory["replay_window"]["eligible_days"] == 0
    step, = store.steps(DAY.isoformat())
    assert not step["snapshots"] and step["invalid_entry_snapshots"] == 1


def test_earlier_epochs_do_not_count_toward_the_current_window_gate(tmp_path):
    from test_joint_research import complete_recording

    data = tmp_path / "data"
    for day in rd.trading_days(10, before=DAY):
        rd.write_day(data, day)
    complete_recording(tmp_path, DAY)
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.initialize(CONFIG)
    result = pipeline.run(rd.after(DAY))
    assert result["status"] == "blocked_trades" and result["work"]["replays"] == 1
    assert result["progress"]["stage"] == "collecting_days" and "training_search" not in result
    current = result["recorded"]
    assert pipeline.store.days()[-1]["seed_epoch"] == STRATEGY_EPOCH
    assert current["first_day"] == DAY.isoformat()
    assert current["eligible_days"] == current["completed_days"] == 1
    assert current["archive_coverage"]["eligible_days"] == current["archive_coverage"]["completed_days"] == 11
    assert current["reach_evidence"]["long_contenders"] == 1
    assert current["archive_coverage"]["reach_evidence"]["long_contenders"] == 11


def test_legacy_review_seed_cannot_authorize_a_new_bracket_replay(tmp_path):
    from test_joint_research import complete_recording
    from god_help_tradebot.recorded_history import seeded_window

    first, second = DAY, DAY + timedelta(days=1)
    data = complete_recording(tmp_path, first)
    path = data / f"{first}.jsonl"
    path.write_text(path.read_text().replace(STRATEGY_EPOCH, "dual-session-v3"))
    pipeline = ResearchPipeline(tmp_path / "research", data)
    pipeline.store.refresh(second)
    legacy = pipeline.replay_window([first.isoformat()], CONFIG)
    assert legacy["trades"] == 1 and legacy["review_seed_gaps"] == 1
    complete_recording(tmp_path, second)
    pipeline.store.refresh(second + timedelta(days=1))
    current = [entry["day"] for entry in seeded_window(pipeline.store.days())]
    assert current == [second.isoformat()]
    assert pipeline.replay_window(current, CONFIG)["review_seed_gaps"] == 0
    assert pipeline.replay_window([first.isoformat(), *current], CONFIG)["review_seed_gaps"] == 1
