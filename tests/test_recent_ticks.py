import gzip
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from god_help_tradebot import recent_ticks as rt
from god_help_tradebot.schedule import EASTERN

NOW = datetime(2026, 12, 16, 21, tzinfo=EASTERN)


def tick(hour=15, minute=59, *, day=NOW, **changes):
    stamp = day.replace(hour=hour, minute=minute, microsecond=123000)
    return dict(time=str(int(stamp.timestamp()*1000)), price="4.3000", volume="9", side="N",
                trading_session="RTH") | changes


def feed(*rows):
    def get(symbol, category, **params):
        assert category == "US_STOCK" and params == {"count": "1000", "trading_sessions": ["RTH"]}
        return SimpleNamespace(status_code=200, json=lambda: dict(symbol=symbol, instrument_id="123", result=rows_list))
    rows_list = list(rows)
    return get


def test_trade_pages_keep_simultaneous_prints_without_counting_reruns(tmp_path):
    get = feed(tick(), tick(), tick(volume="10"), tick(9, 30), tick(day=NOW-timedelta(days=1)),
               tick(19), tick(day=NOW+timedelta(days=1)), tick(trading_session="PRE"))
    result = rt.collect(tmp_path, "UP", get, NOW)
    assert result["prints"] == result["added_prints"] == result["excluded"] == 4
    assert result["opening_prints"] == 1 and result["closing_prints"] == 3
    assert result["observed_minutes"] == 2 and result["age_seconds"] == 18059.877
    assert not result["promotion_eligible"] and result["asof_day"] == "2026-12-16"
    path, = (tmp_path / "recent-ticks" / "2026-12-16").glob("*.gz")
    raw = path.read_bytes()
    page = json.loads(gzip.decompress(raw))
    assert page["prints"] == [tick(), tick(), tick(volume="10"), tick(9, 30)]
    assert page["metadata"]["retrieved_at"] == NOW.isoformat()
    again = rt.collect(tmp_path, "UP", get, NOW + timedelta(hours=9))
    assert again["status"] == "unchanged" and again["added_prints"] == 0 and raw == path.read_bytes()
    rt.collect(tmp_path, "DOWN", get, NOW)
    inventory = rt.summary(tmp_path)
    assert inventory["pages"] == inventory["symbols"] == 2 and inventory["prints"] == 8
    assert inventory["days"] == 1 and inventory["promotion_eligible"] is False
    path.write_bytes(gzip.compress(b"x" * (rt.MAX_PAGE+1)))
    assert rt.summary(tmp_path)["invalid_pages"] == 1 and rt.summary(tmp_path)["prints"] == 4


def test_one_recent_window_per_day_and_early_close(tmp_path):
    early = NOW.replace(month=11, day=27)
    first = rt.collect(tmp_path, "A", feed(tick(11, day=early)), early)
    assert first["status"] == "recorded"
    newer = rt.collect(tmp_path, "A", feed(tick(12, day=early), tick(13, day=early)), early)
    assert newer["prints"] == 1 and newer["excluded"] == 1
    assert rt.collect(tmp_path, "A", feed(tick(10, day=early)), NOW)["status"] == "unchanged"
    rt.collect(tmp_path, "A", feed(tick()), NOW)
    assert rt.summary(tmp_path)["days"] == rt.summary(tmp_path)["prints"] == 2


@pytest.mark.parametrize("bad", [dict(price="NaN"), dict(price="0"), dict(time="bad"), dict(volume="-2"),
                                 dict(symbol="B"), dict(trading_session="ATH")])
def test_invalid_page_never_supplies_prints(tmp_path, bad):
    assert rt.collect(tmp_path, "A", feed(tick(**bad)), NOW)["status"] == "invalid"
    assert not rt.summary(tmp_path)["pages"]


def test_collection_is_bounded_and_sanitized(tmp_path, monkeypatch):
    with pytest.raises(ValueError):
        rt.collect(tmp_path, "../A", feed(tick()), NOW)
    assert rt.collect(tmp_path, "A", feed(), NOW)["status"] == "empty"
    assert rt.collect(tmp_path, "A", feed(*[tick()]*1001), NOW)["status"] == "invalid"
    def fail(*a, **k):
        raise RuntimeError("PRIVATE HTTP Status: 429")
    report = rt.collect(tmp_path, "A", fail, NOW)
    assert report["status"] == "rate_limited" and "PRIVATE" not in str(report)
    monkeypatch.setattr(rt, "MAX_BYTES", 16)
    assert rt.collect(tmp_path, "A", feed(tick()), NOW)["status"] == "storage_blocked"
    monkeypatch.setattr(rt.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert rt.collect(tmp_path, "A", fail, NOW)["status"] == "storage_blocked"
    assert not rt.summary(tmp_path)["pages"]
