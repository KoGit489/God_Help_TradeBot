"""Fixed provider-shaped pages. No brokerage connection or API credentials."""
from datetime import date
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest

from god_help_tradebot import tick_history as th

DAY = date(2025, 11, 28)  # Friday after Thanksgiving, 13:00 Eastern close
OPEN = "2025-11-28T14:30:00"
TRADE = dict(t=OPEN + ".000000015Z", i=1, p=2.0, s=1, c=["@"], z="C", x="V")
BOOK = dict(t=OPEN + ".000000012Z", bp=1.99, ap=2.01, bs=100, c=["R"], z="C", **{"as": 200})


def page(kind, *rows, token=None, **overrides):
    payload = {"symbol": "ABC", kind: rows, "next_page_token": token, **overrides}
    return json.dumps(payload).encode()


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(th, "HTTPSConnection", lambda *a, **kw: pytest.fail("network"))
    monkeypatch.setenv("APCA_API_KEY_ID", "fixture-key")
    monkeypatch.setenv("APCA_API_SECRET_KEY", "fixture-secret")
    monkeypatch.setattr(th.time, "sleep", lambda seconds: None)


def test_read_only_delayed_single_stock_api_uses_real_session_close(tmp_path, monkeypatch):
    urls = []

    class Connection:
        def __init__(self, host, timeout):
            assert host == "data.alpaca.markets"
            assert 0 < timeout < 10

        def request(self, method, url, headers):
            assert method == "GET"
            assert headers == {"APCA-API-KEY-ID": "fixture-key", "APCA-API-SECRET-KEY": "fixture-secret"}
            assert "fixture" not in url
            params = parse_qs(urlsplit(url).query)
            assert params == {"start": ["2025-11-28T09:30:00-05:00"], "end": ["2025-11-28T17:59:59.999999999Z"],
                              "limit": ["10000"], "sort": ["asc"], "feed": ["sip"], "asof": ["-"], "currency": ["USD"]}
            urls.append(url.split("?")[0])

        def getresponse(self):
            kind = urls[-1].split("/")[-1]
            return SimpleNamespace(status=200, read=lambda _: page(kind, BOOK if kind == "quotes" else TRADE))

        def close(self):
            pass

    monkeypatch.setattr(th, "HTTPSConnection", Connection)
    report = th.collect(tmp_path, DAY, "ABC")
    assert set(urls) == {"/v2/stocks/ABC/quotes", "/v2/stocks/ABC/trades"}
    assert report["status"] == "complete" and report["requests"] == 2
    assert not report["promotion_eligible"]
    assert th.collect(tmp_path, DAY, "ABC")["requests"] == 0
    assert b"fixture-secret" not in (tmp_path / th._PATH).read_bytes()


def test_restart_pagination_and_nanosecond_order(tmp_path, monkeypatch):
    calls = []

    def get(session, symbol, kind, token):
        calls.append((kind, token))
        if kind == "trades":
            return 200, page(kind, TRADE, dict(TRADE, c=["Z"]), dict(TRADE, c=["I"]))
        if token is None:
            return 200, page(kind, BOOK, token="page-two")
        return 200, page(kind, dict(BOOK, t=TRADE["t"]), dict(BOOK, t=TRADE["t"], bp=2.02),
                         dict(BOOK, t="2025-11-28T17:59:59.999999999Z"))

    monkeypatch.setattr(th, "_request", get)
    assert th.inventory(tmp_path, DAY, "ABC")["status"] == "missing"
    assert th.collect(tmp_path, DAY, "ABC", max_requests=1)["status"] == "partial"
    assert not th.complete(tmp_path, DAY, "ABC")
    assert "digest" not in th.inventory(tmp_path, DAY, "ABC")
    assert not list(th.events(tmp_path, DAY, "ABC"))
    assert th.collect(tmp_path, DAY, "ABC", max_requests=1)["status"] == "partial"
    report = th.collect(tmp_path, DAY, "ABC", max_requests=1)
    assert calls == [("quotes", None), ("trades", None), ("quotes", "page-two")]
    assert report["source"] == "alpaca_sip"
    assert report["digest"] == th.inventory(tmp_path, DAY, "ABC")["digest"]
    assert len(report["digest"]) == 64
    assert report["quotes"] == 3 and report["quotes_raw"] == 4
    assert report["trades"] == 1 and report["trades_raw"] == 3
    events = list(th.events(tmp_path, DAY, "ABC"))
    assert [e["type"] for e in events] == ["quote", "trade", "quote", "quote"]
    assert events[0]["bid_volume"] == 100 and events[0]["ask_volume"] == 200
    assert events[1]["timestamp_ns"] - events[0]["timestamp_ns"] == 3
    assert events[1]["price"] == 2
    assert events[-1]["time"] == "2025-11-28T17:59:59.999999999Z"
    assert not th.complete(tmp_path, DAY, "OTHER")
    assert not th.complete(tmp_path, date(2025, 12, 1), "ABC")


def test_no_tradeable_book_is_empty(tmp_path, monkeypatch):
    def get(session, symbol, kind, token):
        if kind == "trades":
            return 200, page(kind, TRADE)
        return 200, page(kind, dict(BOOK, bs=0), dict(BOOK, c=["H"]), dict(BOOK, ap=0))

    monkeypatch.setattr(th, "_request", get)
    report = th.collect(tmp_path, DAY, "ABC")
    assert report["status"] == "empty" and report["quotes"] == 0
    assert "digest" not in report
    assert not th.complete(tmp_path, DAY, "ABC")
    assert not list(th.events(tmp_path, DAY, "ABC"))


@pytest.mark.parametrize("bad", [
    page("quotes", BOOK, symbol="XYZ"), page("quotes", BOOK, feed="iex"),
    page("quotes", BOOK, page_token="not-first"), page("quotes", BOOK, synthetic=True),
    page("quotes", dict(BOOK, feed="iex")), page("quotes", dict(BOOK, t=OPEN + "-00:00")),
    page("quotes", dict(BOOK, t="2025-11-28T18:00:00Z")),
    page("quotes", dict(BOOK, t="2025-11-28T14:29:59.999999999Z")),
    page("quotes", dict(BOOK, t=OPEN)), page("quotes", dict(BOOK, z="N")),
    page("quotes", dict(BOOK, bs=True)), page("quotes", dict(BOOK, inferred=True)),
    page("quotes", dict(BOOK, bp=float("nan"))), page("quotes", dict(BOOK, ap=-1)),
    page("quotes", dict(BOOK, t=TRADE["t"]), BOOK), page("quotes", token="empty"),
    b'{"symbol":"ABC","quotes":[]}', b"{", pytest.param(b" " * (th._MAX_PAGE + 1), id="oversized"),
])
def test_invalid_tick_page_cannot_advance_cursor(bad, tmp_path, monkeypatch):
    monkeypatch.setattr(th, "_request", lambda *args: (200, bad))
    assert th.collect(tmp_path, DAY, "ABC")["status"] == "invalid"
    assert th.inventory(tmp_path, DAY, "ABC")["pages"] == 0
    assert not list(th.events(tmp_path, DAY, "ABC"))


def test_repeated_page_token_blocks_chain(tmp_path, monkeypatch):
    monkeypatch.setattr(th, "_request", lambda _, s, k, t: (200, page(k, BOOK if k == "quotes" else TRADE, token="same")))
    assert th.collect(tmp_path, DAY, "ABC")["status"] == "invalid"
    assert th.inventory(tmp_path, DAY, "ABC")["status"] == "partial"
    assert not list(th.events(tmp_path, DAY, "ABC"))


def test_holiday_missing_credentials_unsafe_name_and_future_are_network_free(tmp_path, monkeypatch):
    assert th.collect(tmp_path, date(2025, 11, 27), "ABC")["status"] == "invalid"
    assert th.collect(tmp_path, DAY, "../x")["status"] == "invalid"
    assert th.collect(tmp_path, date(2099, 1, 5), "ABC")["status"] == "not_ready"
    monkeypatch.delenv("APCA_API_SECRET_KEY")
    assert not th.available()
    assert th.collect(tmp_path, DAY, "ABC")["status"] == "missing_credentials"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("code,status", [(401, "permission_blocked"), (403, "permission_blocked"),
                                         (429, "rate_limited"), (500, "retry"), (302, "invalid")])
def test_request_errors_do_not_leak_body_or_create_tapes(tmp_path, monkeypatch, code, status):
    monkeypatch.setattr(th, "_request", lambda *args: (code, b"secret"))
    report = th.collect(tmp_path, DAY, "ABC")
    assert report["status"] == status and report["requests"] == 1
    assert "secret" not in str(report)
    assert not th.complete(tmp_path, DAY, "ABC")
    if code == 429:
        # A different symbol shares the persisted provider cooldown.
        assert th.collect(tmp_path, DAY, "XYZ")["requests"] == 0


def test_file_pair_rolls_back_partial_import_and_does_not_overwrite(tmp_path):
    q, t = tmp_path / "q", tmp_path / "t"
    q.write_bytes(page("quotes", BOOK))
    t.write_bytes(page("trades", TRADE, token="unfinished"))
    assert th.import_files(tmp_path, DAY, "ABC", q, t)["status"] == "invalid"
    assert th.inventory(tmp_path, DAY, "ABC")["pages"] == 0
    t.write_bytes(t.read_bytes() + b"\n" + page("trades", dict(TRADE, t=OPEN + ".000001Z")))
    result = th.import_files(tmp_path, DAY, "ABC", q, t)
    assert result["status"] == "complete" and result["source"] == "alpaca_file_unverified"
    assert result["trades"] == 2 and not result["promotion_eligible"]
    assert th.import_files(tmp_path, DAY, "ABC", q, t)["status"] == "exists"
    assert th.collect(tmp_path, DAY, "ABC")["requests"] == 0
    assert all(e["source"] == result["source"] for e in th.events(tmp_path, DAY, "ABC"))
    with th._database(tmp_path, write=True) as db:
        db.execute("UPDATE pages SET body=x'00' WHERE kind='trades' AND seq=1")
    db.close()
    with pytest.raises(ValueError, match="checksum"):
        next(th.events(tmp_path, DAY, "ABC"))


def test_legacy_lot_sizes_and_storage_reserve(tmp_path, monkeypatch):
    def get(session, symbol, kind, token):
        row = BOOK if kind == "quotes" else TRADE
        return 200, page(kind, dict(row, t="2025-10-31T13:30:00Z", bs=2))

    monkeypatch.setattr(th, "_request", get)
    day = date(2025, 10, 31)
    assert th.collect(tmp_path, day, "ABC")["status"] == "complete"
    assert list(th.events(tmp_path, day, "ABC"))[1]["bid_volume"] == 200
    monkeypatch.setattr(th.shutil, "disk_usage", lambda _: SimpleNamespace(free=0))
    assert th.collect(tmp_path, DAY, "ABC")["status"] == "storage_blocked"


def test_inventory_digest_covers_each_stream_and_later_pages_without_loading_bodies(tmp_path, monkeypatch):
    def collect(quote_price, trade_price):
        q, t = tmp_path / "q", tmp_path / "t"
        q.write_bytes(page("quotes", BOOK, token="next") + b"\n" +
                      page("quotes", dict(BOOK, t=OPEN + ".5Z", ap=quote_price)))
        t.write_bytes(page("trades", dict(TRADE, p=trade_price)))
        root = tmp_path / f"{quote_price}_{trade_price}"
        return th.import_files(root, DAY, "ABC", q, t)["digest"]

    original = collect(3, 2)
    assert len({original, collect(4, 2), collect(3, 1)}) == 3
    db = th._database(tmp_path / "3_2")
    db.set_authorizer(lambda op, table, column, *args: th.sqlite3.SQLITE_DENY if column == "body" else th.sqlite3.SQLITE_OK)
    monkeypatch.setattr(th, "_database", lambda root: db)
    assert th.inventory(tmp_path / "3_2", DAY, "ABC")["digest"] == original
