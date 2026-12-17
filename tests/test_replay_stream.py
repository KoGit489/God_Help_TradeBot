from datetime import date, timedelta

import recorded_days as rd
from test_exits import recorded_hold

from god_help_tradebot import recorded_history as history
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.paper import WEBULL_DEPTH_BASIS
from god_help_tradebot.research import ResearchPipeline

DAY = date(2026, 12, 9)
KEY = DAY.isoformat()
TOMORROW = DAY + timedelta(days=1)


def stream(clock, price=10, *, age=0, symbol="TEST", day=DAY, **options):
    when = rd.at(day, clock)
    book = rd.quote_row(symbol, price, when - timedelta(seconds=age))
    book.update(reference_price_basis=WEBULL_DEPTH_BASIS)
    return dict(time=when.isoformat(), source="webull_sandbox_stream", sampled=True,
                promotion_eligible=False, delayed=False, quotes=[book]) | options


def test_stream_fills_held_bracket_only_after_cutoff_and_invalidates_window_cache(tmp_path):
    data = tmp_path / "data"
    recorded_hold(data, DAY, end="09:36:00")
    config = regular_session_strategy(BotConfig())
    pipeline = ResearchPipeline(tmp_path / "research", data)
    store = pipeline.store
    store.refresh(TOMORROW)
    before, = store.days()
    original = list(store.steps(KEY))
    assert pipeline.replay_window([KEY], config)["open_exposure"]

    def apply(price):
        path = rd.write_lines(data / "shadow", DAY, [stream(t, price, age=1) for t in ("09:36:05", "09:36:15")])
        assert store.refresh(TOMORROW)["compacted_now"] == 1
        after, = store.days()
        assert after["hash"] == before["hash"] and after["band_entry_steps"] == before["band_entry_steps"]
        assert after["stream_quotes"] == 2 and after["steps"] == before["steps"] + 2
        rows = list(store.steps(KEY))
        assert rows[:-2] == original
        for step in rows[-2:]:
            assert set(step) == {"time", "quotes", "bars", "snapshots"}
            assert not step["snapshots"] and not step["bars"]
        assert store.refresh(TOMORROW)["compacted_now"] == 0
        return path, after, pipeline.replay_window([KEY], config)

    _, high, won = apply(14)
    assert won["target_exits"] == 1 and not won["open_exposure"]
    path, low, lost = apply(8)
    assert lost["stop_exits"] == 1 and not lost["open_exposure"]
    assert high["feature_hash"] != low["feature_hash"]
    assert len({item["fingerprint"] for item in (high, low, before)}) == 3
    path.unlink()
    assert store.refresh(TOMORROW)["compacted_now"] == 1
    assert store.days()[0]["fingerprint"] == before["fingerprint"]
    assert list(store.steps(KEY)) == original


def test_stream_cannot_supply_an_entry_borrow_or_review_seed(tmp_path):
    data = tmp_path / "data"
    rd.write_lines(data, DAY, [{"time": rd.at(DAY, "09:30:00").isoformat(),
                               "snapshots": [rd.snapshot_row("TEST", 10, 300000, DAY)], "quotes": []}])
    rd.write_lines(data / "shadow", DAY, [stream("09:30:00"), stream("10:00:00")])
    store = history.RecordedStore(tmp_path / "research", data)
    inventory = store.refresh(TOMORROW)
    assert not inventory["band_eligible_days"] and not list(store.steps(KEY))
    assert not store.days()[0]["seeded_start"]


def test_only_fresh_unique_uncontested_webull_books_survive(tmp_path):
    data = tmp_path / "data"
    rd.write_day(data, DAY)
    spoofed = stream("09:36:05")
    spoofed["quotes"][0]["last"] = 42
    malformed = stream("09:36:10")
    malformed["quotes"][0]["synthetic"] = True
    duplicate = stream("09:37:00")
    rows = [
        stream("09:31:00"), stream("09:35:00"), stream("09:35:10", age=10), stream("09:35:45", age=31),
        stream("09:35:48", age=-1), stream("09:35:50", delayed=True), stream("09:35:51", symbol="UNSEEN"),
        stream("09:35:52", promotion_eligible=True), stream("09:35:53", source="untrusted"),
        stream("09:35:54", selection_checks={}), stream("09:35:55", borrow={}), stream("09:35:56", review_seed={}),
        spoofed, malformed, stream("09:36:20"), stream("09:36:25", 11, age=5),
        duplicate, duplicate, stream("09:37:30", 11), stream("15:59:00", 100), stream("15:59:15", 1, age=5),
        stream("16:00:00"), stream("10:00:00", day=TOMORROW),
    ]
    rd.write_lines(data / "shadow", DAY, rows)
    rd.write_lines(data / "shadow" / "delayed", DAY, [stream("09:36:11")])
    store = history.RecordedStore(tmp_path / "research", data)
    store.refresh(TOMORROW)
    steps = list(store.steps(KEY))
    assert [s["time"] for s in steps] == sorted({s["time"] for s in steps})
    assert [s["time"] for s in steps if any(q["reference_price_basis"] == WEBULL_DEPTH_BASIS for q in s["quotes"])] == [
        duplicate["time"], rd.at(DAY, "09:37:30").isoformat()]


def test_bad_stream_order_or_oversized_file_never_supplants_original_recording(tmp_path, monkeypatch):
    data = tmp_path / "data"
    rd.write_day(data, DAY)
    store = history.RecordedStore(tmp_path / "research", data)
    store.refresh(TOMORROW)
    original = list(store.steps(KEY))
    rd.write_lines(data / "shadow", DAY, [stream("10:00:00"), stream("11:00:00"), stream("10:30:00")])
    store.refresh(TOMORROW)
    assert list(store.steps(KEY)) == original and store.days()[0]["drops"]["invalid_stream"]
    monkeypatch.setattr(history, "MAX_STREAM_BYTES", 1)
    store.refresh(TOMORROW)
    assert "stream_signature" not in store.days()[0] and list(store.steps(KEY)) == original


def test_simultaneous_stream_books_for_both_directions_are_a_single_poll(tmp_path):
    data = tmp_path / "data"
    rows = rd.raw_day_lines(DAY)
    for row in rows:
        if row.get("snapshots"):
            row["snapshots"].append({**row["snapshots"][0], "symbol": "DOWN", "change_percent": -8})
        if row.get("quotes"):
            row["quotes"].append({**row["quotes"][0], "symbol": "DOWN"})
    rd.write_lines(data, DAY, rows)
    rd.write_lines(data / "shadow", DAY, [stream("10:00:00"), stream("10:00:00", symbol="DOWN")])
    store = history.RecordedStore(tmp_path / "research", data)
    store.refresh(TOMORROW)
    added, = (s for s in store.steps(KEY) if s["time"] == rd.at(DAY, "10:00:00").isoformat())
    assert [q["symbol"] for q in added["quotes"]] == ["TEST", "DOWN"]
    assert store.days()[0]["stream_quotes"] == 2
