import json
from datetime import datetime, timedelta

import pytest

from god_help_tradebot.backtest import ExecutionStress, ResearchBroker, merge_observations
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.execution_evidence import observed_borrow, observed_quote
from god_help_tradebot.history_bundle import import_bundle, sha256
from god_help_tradebot.paper import OrderSide, OrderType
from god_help_tradebot.research import audit_dataset, write_json
from god_help_tradebot.schedule import EASTERN, order_window_open


def data(when):
    stamp = when.isoformat()
    quote = dict(symbol="XYZ", bid=10, ask=10.01, last=10, bid_volume=25, ask_volume=50, asof=stamp)
    borrow = {"XYZ": {"asof": stamp, "source": "test-only fixture", "shortable": False}}
    return {"time": stamp, "quotes": [quote], "borrow": borrow}


def test_distinct_observation_clocks_never_backfill_or_refresh_stale_evidence():
    now = datetime(2026, 12, 2, 10, tzinfo=EASTERN)
    def poll(offset):
        return {"time": (now + timedelta(seconds=offset)).isoformat(), "snapshots": [{"symbol": "XYZ"}]}
    tick = data(now)
    learned = {**tick, "time": (now + timedelta(seconds=5)).isoformat()}
    before, _, edge, stale = merge_observations([poll(30), poll(31), learned, poll(4)])
    assert not before["quotes"] and not before["borrow"]
    assert edge["quotes"] == tick["quotes"] and edge["borrow"] == tick["borrow"]
    assert not stale["quotes"] and stale["borrow"] == tick["borrow"]
    broker = ResearchBroker(1000, ExecutionStress(slippage_bps=0, fee_per_share=0))
    broker.now = now
    order = broker.submit_order("XYZ", OrderSide.BUY, 80, OrderType.MARKET)
    broker.now += timedelta(seconds=5)
    late = broker.submit_order("XYZ", OrderSide.BUY, 5, OrderType.MARKET)
    book = observed_quote(tick["quotes"][0], broker.now)
    broker.process_quote(book)
    assert order.filled_quantity == 50 and late.filled_quantity == 0
    broker.now = now + timedelta(seconds=30)
    broker.process_quote(book)
    assert broker.get_latest_quote("XYZ").asof == now and order.filled_quantity == 50
    broker.now += timedelta(microseconds=1)
    assert broker.get_latest_quote("XYZ") is None


@pytest.mark.parametrize("bad", [
    {"asof": None}, {"asof": "2026-12-02T10:00:00"}, {"asof": "2026-12-02T10:00:01-05:00"},
    {"asof": "2026-12-02T09:59:29-05:00"}, {"reference_price_basis": "quoted_midpoint_not_trade_price"},
    {"bid_volume": 0}, {"ask_volume": "NaN"}, {"bid": "Infinity"}, {"synthetic": True},
])
def test_unverified_book_never_prices_an_order(bad):
    now = datetime(2026, 12, 2, 10, tzinfo=EASTERN)
    assert observed_quote({**data(now)["quotes"][0], **bad}, now) is None


def test_timestamped_borrow_requires_a_named_source_and_known_unexpired_boolean():
    now = datetime(2026, 12, 2, 10, tzinfo=EASTERN)
    row = data(now)["borrow"]["XYZ"]
    assert observed_borrow(row, now) is False
    for invalid in (True, {**row, "source": ""}, {**row, "shortable": "false"}, {**row, "expires_at": now.isoformat()},
                    {**row, "asof": (now + timedelta(seconds=1)).isoformat()}, {**row, "asof": (now - timedelta(days=2)).isoformat()}):
        assert observed_borrow(invalid, now) is None


def test_input_archive_cannot_restamp_or_launder_imported_depth(tmp_path):
    from god_help_tradebot.historical_inputs import HistoricalInputArchive

    archive = HistoricalInputArchive(tmp_path / "archive")
    now = datetime(2026, 12, 2, 10, tzinfo=EASTERN)
    stale = {**data(now)["quotes"][0], "asof": (now - timedelta(seconds=31)).isoformat(), "available_at": now.isoformat()}
    archive.ingest("XYZ", "quotes", [stale], now, source="fixture")
    step = {"time": now.isoformat(), "snapshots": [{"symbol": "XYZ"}]}
    archive.overlay_steps([step], tmp_path / "no-features")
    assert not step.get("quotes")
    with pytest.raises(ValueError, match="authentic evidence"):
        archive.ingest("XYZ", "quotes", [{**stale, "synthetic": True}], now, source="fixture")
    with pytest.raises(ValueError, match="explicit aware"):
        archive.ingest("XYZ", "borrow", [{"shortable": True}], now, source="fixture")


def package(directory):
    from god_help_tradebot.selection_signals import SELECTION_RULES
    # Entirely offline contract fixture; not market evidence.
    now = datetime(2026, 12, 3, 9, 30, tzinfo=EASTERN)
    days = [now - timedelta(days=n) for n in reversed(range(165)) if order_window_open(now - timedelta(days=n))][-90:]
    tape = []
    for when in days:
        tick = data(when)
        tick.update(snapshots=[dict(symbol="XYZ", price=10, change_percent=1, volume=300, average_volume=100,
                                    bid=10, ask=10.01, day_low=9.9, day_high=10.2,
                                    selection_rules=SELECTION_RULES, selection_asof=when.isoformat(),
                                    selection_history_days=3, same_time_relative_volume=2,
                                    market_relative_strength=1)],
                    confirmations={"XYZ": {"bullish": dict(score=.8, passed=True, signals_present=5, asof=when.isoformat(),
                                                          large_flow_ratio=.8, analyst_buy_ratio=.6, news_article_count=1,
                                                          pattern_score=.7, orderflow_score=.8)}})
        tape.append(tick)
    path = directory / "tape.jsonl"
    directory.mkdir()
    path.write_text("".join(json.dumps(tick) + "\n" for tick in tape), encoding="utf-8")
    source = dict(source="contract fixture", source_ref="pytest only", coverage_start=str(days[0].date()),
                  coverage_end=str(now.date()), retrieved_at=now.isoformat(), complete=True)
    known = (days[0] - timedelta(days=10)).isoformat()
    write_json(directory / "members.json", {**source, "point_in_time": True, "includes_delisted": True, "records": [
        dict(symbol="XYZ", listed_at="2001-10-01", available_at=known),
        dict(symbol="OLD", listed_at="2010-10-01", delisted_at=str(days[0].date()), available_at=known)]})
    write_json(directory / "actions.json", {**source, "records": [
        dict(symbol="OLD", type="dividend", amount="0.2", effective_at=days[0].isoformat(), available_at=known)]})
    manifest = dict(dataset_id="test-only", source="fixture", source_ref="test tape", point_in_time=True,
                    includes_delisted=True, corporate_actions_complete=True, files=["tape.jsonl"],
                    universe_file="members.json", corporate_actions_file="actions.json",
                    coverage_mode="maximum_available", available_window_verified=True,
                    available_start=source["coverage_start"], available_end=source["coverage_end"],
                    sha256={p.name: sha256(p) for p in directory.iterdir()})
    write_json(directory / "manifest.json", manifest)
    return now


def test_old_bundle_without_selection_evidence_cannot_certify_new_strategy(tmp_path):
    source = tmp_path / "old"
    now = package(source)
    path = source / "tape.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    for row in rows:
        snapshot = row["snapshots"][0]
        for key in ("selection_rules", "selection_asof", "selection_history_days",
                    "same_time_relative_volume", "market_relative_strength"):
            snapshot.pop(key)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    manifest = json.loads((source / "manifest.json").read_text())
    manifest["sha256"]["tape.jsonl"] = sha256(path)
    write_json(source / "manifest.json", manifest)
    report, _ = audit_dataset(source, now, regular_session_strategy(BotConfig()))
    assert not report["ready"]
    assert "matched-time volume or market-relative strength evidence unavailable" in report["reasons"]


def test_bundle_installs_only_after_matching_offline_audit(tmp_path):
    source, root = tmp_path / "licensed", tmp_path / "isolated"
    now = package(source)
    dry = import_bundle(source, root, install=False, now=now)
    assert dry["ready"], dry["reasons"]
    assert not root.exists()
    assert dry["executable_quotes"] == dry["trading_days"] == dry["borrow_observations"] == 90
    assert import_bundle(source, root, install=True, now=now) == dry
    replayed, steps = audit_dataset(root / "history", now, regular_session_strategy(BotConfig()))
    assert replayed["fingerprint"] == dry["fingerprint"]
    # Apply the reference event even when the symbol was absent from that poll's snapshots.
    assert steps[0]["corporate_actions"] == [dict(symbol="OLD", type="dividend", amount="0.2")]
    with pytest.raises(ValueError, match="refusing to replace"):
        import_bundle(source, root, install=True, now=now)
    with (source / "members.json").open("a", encoding="utf-8") as out:
        out.write("\n")
    refused = import_bundle(source, tmp_path / "other", install=True, now=now)
    assert not refused["ready"] and any("SHA-256" in r for r in refused["reasons"])
    assert not (tmp_path / "other" / "history").exists()


def test_declarations_without_membership_or_actions_source_are_not_proof(tmp_path):
    source = tmp_path / "licensed"
    now = package(source)
    path = source / "manifest.json"
    manifest = json.loads(path.read_text())
    del manifest["universe_file"], manifest["corporate_actions_file"]
    manifest["universe"] = [{"symbol": "XYZ", "listed_at": "2000-01-01", "delisted_at": "2099-01-01"}]
    write_json(path, manifest)
    report = import_bundle(source, tmp_path / "isolated", install=False, now=now)
    assert not report["ready"]
    assert {"missing verified reference file: corporate_actions_file", "missing verified reference file: universe_file"} <= set(report["reasons"])


def test_traversal_cannot_import_a_file_outside_the_bundle(tmp_path):
    source = tmp_path / "package"
    source.mkdir()
    write_json(tmp_path / "outside.json", [])
    write_json(source / "manifest.json", {"files": ["../outside.json"]})
    with pytest.raises(ValueError, match="dataset-local"):
        import_bundle(source, tmp_path / "isolated", install=True, now=datetime.now(EASTERN))
