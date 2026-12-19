"""Fixed evaluation dates, original observations and no substitutes."""
from datetime import date, datetime, time
import json

from god_help_tradebot import locked_validation as lock
from god_help_tradebot.schedule import EASTERN


def stamp(day):
    return datetime.combine(date.fromisoformat(day), time(18), tzinfo=EASTERN)


START = "2026-12-18"
DATES = lock._period(date.fromisoformat(START))


def sample(days):
    return dict(rules="test", session_days=days, promotion_eligible=False,
                forward_rows=[dict(day=day, symbol="TEST", model=model, rank=1, side="short",
                                   outcome="target" if model == lock.TRIAL else "stop", ambiguous_stop=False)
                              for day in days for model in (lock.BASE, lock.TRIAL)])


def test_drain_archive_before_sealing_without_delaying_paper_dates(tmp_path):
    plan = lock.audit(tmp_path, sample([START]), stamp(START), [])
    assert plan["status"] == "collecting" and plan["blocks"][0]["first"] == "2026-12-21"
    assert not plan["promotion_eligible"] and plan["historical_sessions"] == 1
    partial = sample([START, *DATES[:-1]])
    next_day = stamp(DATES[-1])
    pending = lock.audit(tmp_path, partial, next_day, [], [DATES[1]])
    block = pending["blocks"][0]
    assert block["rosters_sealed"] == block["waiting_on_archive"] == 20
    assert block["recorder_gaps"] == 1 and block["paired"] is None
    assert len(pending["blocks"]) == 2
    partial["tracked_through"] = DATES[-2]
    assert lock.audit(tmp_path, partial, next_day, [], [DATES[1]])["blocks"][0]["sealed"] == 19
    partial["tracked_through"] = DATES[-1]
    done = lock.audit(tmp_path, partial, next_day, [], [DATES[1]])
    assert done["plan_digest"] == plan["plan_digest"]
    assert done["blocks"][0]["missing_archive"] == 1 and done["blocks"][0]["paired"]["gained"] == 19
    changed = lock.audit(tmp_path, dict(sample([START, *DATES]), tracked_through=DATES[-1]), next_day, [])
    assert changed["status"] == "source_changed"
    assert changed["changed_sessions"] == [DATES[1], DATES[-1]]
    assert changed["blocks"] == done["blocks"]


def test_no_early_lock_or_backdated_data(tmp_path):
    assert lock.audit(tmp_path, {}, stamp(START), [])["status"] == "waiting_for_history"
    plan = lock.audit(tmp_path, sample([START, *DATES]), stamp(START), [])
    assert plan["historical_sessions"] == 1
    partial = stamp(DATES[0]).replace(hour=16, minute=19)
    assert lock.audit(tmp_path, sample([START]), partial, [])["blocks"][0]["rosters_sealed"] == 0
    assert lock.audit(tmp_path, sample([START]), partial.replace(minute=20), [])["blocks"][0]["rosters_sealed"] == 1


def test_duplicate_rank_and_tampering_are_detected_without_repair(tmp_path):
    rows = sample([START])
    rows["forward_rows"] *= 2
    assert lock.audit(tmp_path, rows, stamp(START), [])["status"] == "invalid"
    lock.audit(tmp_path, sample([START]), stamp(START), [])
    plan, = tmp_path.rglob("plan.json")
    raw = json.loads(plan.read_text())
    raw["content"]["through"] = "2000-01-01"
    plan.write_text(json.dumps(raw))
    assert lock.audit(tmp_path, sample([START]), stamp(START), [])["status"] == "invalid"
    assert json.loads(plan.read_text()) == raw
