"""Synthetic fixtures exercise diagnostic history only. No credentials, network or trading."""
from dataclasses import asdict
from datetime import datetime, timedelta
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from god_help_tradebot import history_recovery as history
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.selection_signals import REACH_RULES
from god_help_tradebot.webull_history import WebullHistoryResearch

NOW = datetime(2026, 12, 7, 19, tzinfo=EASTERN)
DAY = NOW.date().isoformat()
OPEN = NOW.replace(hour=9, minute=30)
PRIOR = OPEN - timedelta(days=3)


def raw(symbol, down=False, pre=32):
    return asdict(MarketSnapshot(symbol, 10, -15 if down else 3, 2000000 if down else 500000,
                      100000, 9.99, 10.01, 10 if down else 9.5, 10.5,
                      premarket_range=pre, reach_asof=OPEN.isoformat(), reach_rules=REACH_RULES))


def seed(root, rows=None, now=NOW):
    data = root.parent / "data"
    data.mkdir(exist_ok=True)
    rows = [raw("UP"), raw("DROP", True), raw("OTHER", pre=4)] if rows is None else rows
    (data / f"{DAY}.jsonl").write_text("".join(json.dumps(
        dict(time=OPEN.replace(minute=m).isoformat(), snapshots=rows))+"\n" for m in (30, 31, 33)))
    return history.refresh(root, data, now, deadline=float("inf"))


def fetch(names, category, timespan, **kw):
    assert category == "US_STOCK" and timespan == "M5" and len(names) <= 20
    assert kw["trading_sessions"] == ["PRE", "RTH"] and kw["count"] == 1200 and not kw["real_time_required"]
    stamp = datetime.fromtimestamp(kw["end_time"]/1000, EASTERN)-timedelta(minutes=5)
    return SimpleNamespace(status_code=200, json=lambda: {"result": [dict(symbol=s, result=[
        dict(time=stamp.isoformat(), open=10, low=9, high=11, close=10, volume=10)]) for s in names]})


def test_pairs_priority_closed_sessions_dedupe_and_resumable_supplements(tmp_path):
    root = tmp_path / "webull"
    report = seed(root)
    assert not report["promotion_eligible"]
    assert report["priority_pairs"] == {"long": 1, "short": 1}
    assert report["candidate_pairs"] == report["unknown_pairs"] == 3
    assert report["initial_intraday"] == {"missing": 3}
    assert report["tickers"] == 3 and report["cohorts"] == 1
    assert history.days(root) == [DAY]
    assert [t.minute for t, _ in history.scans(root, DAY, offset=1)] == [31]
    data = tmp_path / "data"
    again = history.refresh(root, data, NOW, deadline=float("inf"))
    assert not again["indexed"] and report["priority_pairs"] == again["priority_pairs"]
    with history.database(root) as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE priority=0").fetchone()[0] == 4
    old = history.stamp(root, DAY)
    calls = []
    result = history.tick(root, NOW, lambda names, *a, **kw: calls.extend(names) or fetch(names, *a, **kw))
    assert set(calls) == {"UP", "DROP"}
    assert result["status"] == "collected" and result["origin"] == "scan"
    assert old != history.stamp(root, DAY)
    assert history.tick(root, NOW, fetch) is None
    assert history.symbols(root, DAY, trailing=True) == ["DROP", "UP"]
    assert len(history.Archive(root, DAY)._load("DROP")[0]) == 1
    assert not (root / "backfill.json").exists()
    assert not (root / "bars").exists()


def test_no_trading_period_reads_and_pause_reconciliation_and_backoff(tmp_path):
    root = tmp_path / "webull"
    assert seed(root, now=OPEN)["status"] == "deferred_for_trading"
    assert seed(root, now=OPEN.replace(hour=6))["dates"] == 0
    seed(root)
    def forbidden(*a, **kw):
        pytest.fail("unexpected collection")
    assert history.tick(root, OPEN.replace(hour=15), forbidden) is None
    (root / "backfill.pause").touch()
    assert history.tick(root, NOW, forbidden) is None
    (root / "backfill.pause").unlink()
    loop = SimpleNamespace(config=regular_session_strategy(BotConfig()), _now=lambda: NOW, performance_store=None,
                           exit_plans={}, _pending_limit={}, _pending_exits={}, _rate_limit_backoff_active=False,
                           _consecutive_errors=0, _discovery_window=None, _discovery_cache=[])
    calls = []
    collector = WebullHistoryResearch(root, lambda *a, **kw: calls.append(a) or SimpleNamespace(status_code=429))
    collector.seeded_at = NOW
    collector.minute.state_path.write_text('{"symbols":{},"request_slot":2}')
    loop._pending_limit = {"abc": 1}
    assert collector.tick(loop)["status"] == "deferred_for_trading" and not calls
    loop._pending_limit = {}
    assert collector.tick(loop)["status"] == "rate_limited"
    assert collector.tick(loop)["status"] == "cooldown"
    assert history.tick(root, NOW+timedelta(minutes=3), forbidden) is None
    assert history.tick(root, NOW+timedelta(minutes=6),
                        lambda *a, **kw: SimpleNamespace(status_code=403))["status"] == "permission_blocked"
    assert history.tick(root, NOW+timedelta(minutes=10), forbidden) is None


def test_large_uncapped_sightings_preserve_frozen_members_and_actual_board_time(tmp_path):
    root = tmp_path / "webull"
    root.mkdir()
    (root / "backfill-roster.json").write_text('[{"symbol":"OLD"}]')
    data = tmp_path / "data"
    (data / "top_movers").mkdir(parents=True)
    (data / "top_movers" / "2026-12-04.json").write_text(json.dumps(dict(
        day="2026-12-04", captured_at="2026-12-05T11:00:00-05:00",
        lists={"losers:DAY_1": [dict(symbol="LATE", price=5, change_ratio=-.5)]})))
    rows = [dict(symbol=s, change_percent=(-1 if i % 2 else 2), price=5)
            for i, s in enumerate(["OLD"]+[f"A{j}" for j in range(2120)])]
    report = seed(root, rows)
    assert report["tickers"] == 2122 and report["cohorts"] == 1
    assert history.sightings(root)["LATE"] == "2026-12-05"
    with history.database(root) as db:
        row = db.execute("SELECT * FROM cohorts").fetchone()
        members = history.unpack(row)["members"]
        assert len(members) == 600 and all(r["symbol"] != "OLD" for r in members)
        assert [r["side"] for r in members[:4]] == ["long", "short"] * 2
    later = history.refresh(root, data, NOW+timedelta(days=7), deadline=float("inf"))
    assert later["cohorts"] == 2
    with history.database(root) as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE origin='follow_up'").fetchone()[0] == 600
        assert db.execute("SELECT checksum FROM cohorts WHERE day=?", (DAY,)).fetchone()[0] == row["checksum"]


def batch(root, records, provider="A", version="v1", valid=True):
    path = root.parent / "licensed.json"
    path.write_text(json.dumps(dict(authorized=valid, provider=provider, version=version,
                                   retrieved_at=NOW.isoformat(), records=records)))
    return history.import_provider(root, path, now=NOW, checksum=sha256(path.read_bytes()).hexdigest())


def fact(kind, **kwargs):
    return dict(kind=kind, symbol="ABC", permanent_id="stock-id", available_at="2026-11-30T09:00:00-05:00", **kwargs)


def page(when=OPEN, price=10):
    row = fact("M5", sessions=["PRE", "RTH"], adjustment="unadjusted", day=when.date().isoformat(),
               ohlcv=[[int(when.timestamp()), price, price, price, price, 100]])
    row["available_at"] = NOW.isoformat()
    return row


def test_dated_import_identity_delisting_actions_halts_conflicts_and_backup(tmp_path):
    root = tmp_path / "webull"
    listing = fact("listing", listed_at="2026-11-01T04:00:00-05:00", delisted_at="2026-12-08T04:00:00-05:00",
                   issuer_id="issuer", event_id="catalyst")
    action = fact("action", type="split", ratio=2, effective_at="2026-12-07T00:00:00-05:00")
    halt = fact("halt", start=OPEN.isoformat(), end=OPEN.replace(minute=45).isoformat())
    halt["available_at"] = OPEN.replace(minute=35).isoformat()
    records = [listing, action, halt, page(), page(PRIOR, 20)]
    assert batch(root, records)["status"] == "imported"
    assert batch(root, records)["status"] == "unchanged"
    assert history.listed(root, DAY) == ["ABC"]
    assert history.listed(root, "2026-12-08") == []
    assert not history.Archive(root, "2026-12-08").safe("ABC")
    archive = history.Archive(root, DAY)
    assert archive.metadata("ABC")["issuer_id"] == "issuer"
    assert archive.identity("ABC") == "stock-id"
    assert archive.requires_rebuild("ABC")
    assert archive.halted("ABC", OPEN) is None
    assert archive.halted("ABC", OPEN.replace(minute=37))
    assert not archive.halted("ABC", OPEN.replace(minute=45))
    t, values = archive._load("ABC")
    assert len(t) == 2 and list(values) == [10, 10, 10, 10, 200, 10, 10, 10, 10, 100]
    assert batch(root, [page(price=11)], provider="B")["status"] == "imported"
    archive = history.Archive(root, DAY)
    assert len(archive._load("ABC")[0]) == 1
    assert archive.conflicts["ABC"] == 1
    copy = tmp_path / "backup" / history.NAME
    assert history.backup(root, copy)["partitions"] == 6
    assert history.Archive(copy.parent, DAY).identity("ABC") == "stock-id"
    with history.database(root, write=True) as db, db:
        db.execute("UPDATE facts SET checksum='broken'")
    with pytest.raises(ValueError):
        history.backup(root, copy)
    assert history.verify(copy)["partitions"] == 6


@pytest.mark.parametrize("bad", [dict(synthetic=True), dict(available_at=NOW.replace(hour=21).isoformat()),
                                  dict(adjustment="split"), dict(inferred=True), dict(day="2026-12-05"),
                                  dict(symbol="../BAD"), dict(ohlcv=[[int(OPEN.timestamp()),1,2,1,9,10]])])
def test_bad_evidence_rolls_back_whole_batch(tmp_path, bad):
    root = tmp_path / "webull"
    with pytest.raises(ValueError):
        batch(root, [page(PRIOR), dict(page(), **bad)])
    assert not history.days(root, include_bars=True)
    with pytest.raises(ValueError):
        batch(root, [page()], valid=False)
    assert batch(root, [page()])["status"] == "imported"
    with pytest.raises(ValueError):
        batch(root, [page(PRIOR)])
    assert not history.Archive(root, DAY)._load("ABC")[0]


def test_reused_ticker_conflicting_listing_fails_closed(tmp_path):
    root = tmp_path / "webull"
    listing = fact("listing", listed_at="2025-11-01T04:00:00-04:00")
    assert batch(root, [listing, dict(listing, permanent_id="different"), page()])["status"] == "imported"
    assert not history.Archive(root, DAY).safe("ABC")
    assert not history.listed(root, DAY)
    assert not history.Archive(root, DAY)._load("ABC")[0]


def test_resumable_publication_dedup_and_delayed_inputs(tmp_path, monkeypatch):
    root, data = tmp_path / "webull", tmp_path / "data"
    data.mkdir()
    rows = [raw(f"LONG{i}") for i in range(25)] + [raw(f"SHORT{i}", True) for i in range(10)]
    rows.extend([dict(raw("STALE"), asof=(OPEN - timedelta(seconds=17)).isoformat()),
                 dict(raw("FUTURE"), available_at=(OPEN + timedelta(minutes=8)).isoformat()),
                 dict(raw("DELAYED"), delayed=True)])
    path = data / f"{DAY}.jsonl"
    path.write_text("".join(json.dumps(dict(time=OPEN.replace(second=i).isoformat(), snapshots=rows))+"\n"
                            for i in range(9)))
    with monkeypatch.context() as patch:
        rank = history.rank_opening_profiles
        calls = []
        def observe(*a, **kw):
            calls.append(True)
            return rank(*a, **kw)
        patch.setattr(history, "rank_opening_profiles", observe)
        patch.setattr(history, "monotonic", lambda: len(calls))
        report = history.refresh(root, data, NOW, deadline=5)
        assert report["status"] == "partial"
        assert not history.days(root)
        assert not list(history.scans(root, DAY))
    report = history.refresh(root, data, NOW, deadline=float("inf"))
    assert report["priority_pairs"] == {"long": 25, "short": 10}
    assert report["candidate_pairs"] == report["tickers"] == 35
    assert report["initial_premarket"] == {"missing": 35}
    assert [t.second for t, values in history.scans(root, DAY, offset=3) if len(values) == 35] == list(range(3,9))
    assert history.verify(root/history.NAME)["partitions"] >= 4


def test_supplement_conflicts_and_sparse_path_remain_distinct(tmp_path):
    root = tmp_path / "webull"
    with history.database(root, write=True, create=True) as db, db:
        history.save_page(db, "UP", DAY, [[int(OPEN.timestamp()),10,10,10,10,1]], "Webull OpenAPI", NOW)
    report = seed(root)
    assert report["initial_intraday"] == {"sparse": 1, "missing": 2}
    assert report["initial_premarket"] == {"missing": 3}
    assert history.symbols(root, "2026-12-08") == []
    assert history.symbols(root, "2026-12-08", trailing=True) == ["UP"]
    assert not history.symbols(root, "2027-01-07", trailing=True)
    old = history.stamp(root, DAY)
    folder = root / "inputs" / "corporate_actions"
    folder.mkdir(parents=True)
    (folder / "UP.json").write_text('{"records":[]}')
    assert history.stamp(root, DAY) != old


def test_multi_year_authorized_archives_do_not_patch_locked_study(tmp_path):
    root = tmp_path / "webull"
    root.mkdir()
    frozen = b'{"status":"finished","jobs":[]}'
    (root / "backfill.json").write_bytes(frozen)
    prior = OPEN.replace(year=2023)
    listing = dict(fact("listing", listed_at="2022-12-07T00:00:00-05:00"), available_at="2022-12-08T00:00:00-05:00")
    assert batch(root, [listing, page(prior)])["status"] == "imported"
    assert history.days(root, include_bars=True) == ["2023-12-07"]
    assert history.Archive(root, "2023-12-07")._load("ABC")[0][0] == prior.timestamp()
    assert (root / "backfill.json").read_bytes() == frozen
    with pytest.raises(ValueError):
        batch(root, [page(prior.replace(year=2020))], provider="B")


def test_repeated_provider_failure_preserves_unrelated_jobs(tmp_path):
    root = tmp_path / "webull"
    seed(root)
    def broken(*a, **kw):
        raise OSError("unavailable")
    for i in range(3):
        assert history.tick(root, NOW+timedelta(minutes=6*i), broken)["status"] == "retry"
    with history.database(root) as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE state='retry_exhausted'").fetchone()[0] == 2
    assert history.tick(root, NOW+timedelta(minutes=18), fetch)["status"] == "collected"
    assert history.tick(root, NOW+timedelta(days=200), broken) is None
    with history.database(root) as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE state='outside_provider_horizon'").fetchone()[0]
