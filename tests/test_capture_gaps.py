"""A late capture gap must withdraw simulated evidence without changing the primary tape."""
from datetime import timedelta
from decimal import Decimal

import pytest
import recorded_days as rd
import test_fallback_study as fb
import test_replay_stream as stream
from test_shadow_capture import CONFIG, NOW, SESSION, message, snapshot

from god_help_tradebot import fallback_study, shadow_capture as sc, shadow_replay, shadow_study
from god_help_tradebot.alternative_capture import boundary
from god_help_tradebot.capture_health import gap_path, impaired
from god_help_tradebot.recorded_history import RecordedStore
from god_help_tradebot.schedule import get_trading_session


def test_interruption_censors_observed_delayed_and_entry_delay_paths(tmp_path):
    day = sc.CaptureDay(tmp_path, SESSION)
    day.roster(NOW, NOW, [], [snapshot("UP", ready=False)], CONFIG)
    for offset in (0, 5, 15, 30, 35):
        stamp = NOW + timedelta(seconds=offset)
        quote = message(stamp)
        if offset == 35:
            quote.bids[0].price, quote.asks[0].price = Decimal("14"), Decimal("14.01")
        for received in (stamp, stamp + timedelta(minutes=15)):
            day.stream_sample(*sc._sample("quote", quote, received, SESSION, day.watched))

    def replay():
        return shadow_replay.replay(tmp_path, NOW.date(), SESSION.market_close)

    before = replay()
    assert not before["impaired"]
    for bucket in ("rows", "delayed"):
        assert shadow_replay.metrics(before[bucket])["long"]["equal_day_target_rate"] == 1
    assert shadow_replay.delay_study(before["rows"])["5"]["long"]["paired_paths"] == 1
    args = tmp_path / "research", tmp_path, SESSION.market_close + timedelta(minutes=21)
    assert shadow_study._history(*args, float("inf"))[:2] == (1, [])
    boundary(tmp_path, SESSION, "gap", NOW, "dropped")
    boundary(tmp_path, SESSION, "recovered", NOW + timedelta(seconds=2), "restored")
    assert shadow_study._history(*args, 0) == (0, [str(NOW.date())], [], [])
    _, _, cached, late = shadow_study._history(*args, float("inf"))
    assert cached[0]["impaired"] and late[0]["impaired"]
    after = replay()
    assert after["impaired"]
    for bucket in ("rows", "delayed"):
        row, = after[bucket]
        assert row["impaired"] and row["path_gap"] and row["exit"] == "target"
        metrics = shadow_replay.metrics([row])["long"]
        assert metrics["impaired_paths"] == metrics["candidates"] == 1
        assert metrics["equal_day_target_rate"] is metrics["equal_day_net_per_share"] is None
        assert not metrics["exits"] and not metrics["excursions"]["paths"]
    delays = shadow_replay.delay_study(after["rows"])
    for seconds in ("5", "15", "30"):
        trial = after["rows"][0]["entry_delays"][seconds]
        assert trial["impaired"] and trial["path_gap"]
        result = delays[seconds]["long"]
        assert not result["paired_paths"] and result["statuses"] == {"impaired": 1}
        assert result["delayed_target_rate"] is result["baseline_target_rate"] is None


def test_primary_decision_context_exists_even_without_a_shadow_roster(tmp_path):
    trace = dict(version=1, tier="main", entry=dict(symbol="DOWN", side="SHORT", fallback=False))
    rd.write_lines(tmp_path, NOW.date(), [dict(time=NOW.isoformat(), decision_trace=trace)])
    result = shadow_replay.replay(tmp_path, NOW.date(), NOW)
    assert not result["rows"] and not result["delayed"]
    assert result["decision_context"]["submitted"] == dict(symbol="DOWN", side="short", at=NOW.isoformat())


def test_torn_append_on_restart_marks_day_without_removing_prior_lines(tmp_path):
    day = sc.CaptureDay(tmp_path, SESSION)
    day.roster(NOW, NOW, [], [snapshot("UP", ready=False)], CONFIG)
    with day.path.open("ab") as out:
        out.write(b'{"quotes":')
    original = day.path.read_bytes()
    restored = sc.CaptureDay(tmp_path, SESSION)
    assert restored.watched == day.watched and restored.path.read_bytes() == original + b"\n"
    assert impaired(tmp_path, NOW.date())


def test_impaired_day_excluded_even_with_a_previously_valid_fallback_cache(tmp_path):
    rows = [fb.frame(0, [fb.leader()], books=[("ABC", 10)]), fb.frame(5, books=[("ABC", 11)])]
    before, _ = fb.run(tmp_path, rows)
    assert before["reversal"]["bracket"]["long"]["equal_day_target_rate"] == 1
    data = tmp_path / "data"
    boundary(data, fb.SESSION, "gap", fb.START, "dropped")
    after = fallback_study.build(tmp_path / "research", data, fb.CLOSE, seconds=0)
    assert after["impaired_days"] == [str(fb.DAY)] and not after["days"]
    assert after["status"] == "incomplete" and not after["pending_days"]
    assert not after["strategies"] and not after["post_entry_strategies"]
    # An independent intact day remains usable, with no credit for the old target.
    earlier = rd.trading_days(1, before=fb.DAY)[0]
    stamps = [rd.at(earlier, clock) for clock in ("09:45:00", "09:45:05")]
    rd.write_lines(data / "fallback", earlier, [
        dict(time=when.isoformat(), picks=[fb.leader()] if not i else [], promotion_eligible=False,
             quotes=[rd.quote_row("ABC", 10 - i, when)]) for i, when in enumerate(stamps)])
    mixed = fallback_study.build(tmp_path / "research", data, fb.CLOSE)
    assert mixed["days"] == 1 and mixed["impaired_days"] == [str(fb.DAY)]
    assert mixed["strategies"]["reversal"]["bracket"]["long"]["equal_day_target_rate"] == 0


def test_new_health_marker_withdraws_merged_stream_and_preserves_primary(tmp_path):
    data = tmp_path / "data"
    rd.write_day(data, stream.DAY)
    store = RecordedStore(tmp_path / "research", data)
    store.refresh(stream.TOMORROW)
    before, = store.days()
    primary = list(store.steps(stream.KEY))
    rd.write_lines(data / "shadow", stream.DAY, [stream.stream("10:00:00", 14)])
    store.refresh(stream.TOMORROW)
    merged, = store.days()
    assert merged["stream_quotes"] == 1 and merged["fingerprint"] != before["fingerprint"]
    session = get_trading_session(stream.DAY)
    boundary(data, session, "gap", session.market_open, "dropped")
    # Even an incomplete line must withdraw the supplemental data.
    gap_path(data, stream.DAY).write_bytes(b'{"event"')
    pending = store.refresh(stream.TOMORROW, deadline=0)
    assert pending["pending_compaction"] == [stream.KEY] and not store.days()
    with pytest.raises(ValueError, match="primary-only"):
        store.steps(stream.KEY)
    assert store.refresh(stream.TOMORROW)["compacted_now"] == 1
    after, = store.days()
    assert "stream_signature" not in after and "stream_quotes" not in after
    assert after["fingerprint"] == before["fingerprint"] and list(store.steps(stream.KEY)) == primary
    assert store.refresh(stream.TOMORROW)["compacted_now"] == 0
