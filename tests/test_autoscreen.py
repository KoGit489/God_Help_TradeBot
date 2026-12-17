from decimal import Decimal

import pytest

from god_help_tradebot import BotConfig, WebullSdkSession, WebullSandboxBroker
from god_help_tradebot.autoscreen import (
    auto_screen_snapshots,
    enrich_with_quotes,
    fetch_top_gainers,
    screener_row_to_snapshot,
)
from god_help_tradebot.paper import Quote
from god_help_tradebot.screen import MarketSnapshot


class _FakeResponse:
    def __init__(self, payload, status_code: int = 200) -> None:
        self._payload = payload
        self.status_code = status_code

    def json(self):
        return self._payload


class _InvalidSymbolError(RuntimeError):
    http_status = 417
    error_code = "INVALID_SYMBOL"


class _FakeScreener:
    def __init__(self, rows) -> None:
        self._rows = rows

    def list_gainers_losers(self, rank_type, category, sort_by, direction=None):
        return _FakeResponse(self._rows)

    def list_most_active(self, category, rank_type, sort_by, direction=None):
        return _FakeResponse(self._rows)


class _FakeMarketData:
    def __init__(self, quotes: dict[str, Quote]) -> None:
        self._quotes = quotes
        self.batch_calls = 0

    def get_snapshot(self, symbols, category):
        tickers = [symbols] if isinstance(symbols, str) else list(symbols)
        self.batch_calls += 1
        rows = []
        for ticker in tickers:
            quote = self._quotes.get(ticker.upper())
            if quote is not None:
                rows.append({
                    "symbol": quote.symbol,
                    "price": str(quote.last),
                    "bid": str(quote.bid),
                    "ask": str(quote.ask),
                    "ovn_price": str(quote.overnight_price) if quote.overnight_price is not None else None,
                    "ovn_change_ratio": str(Decimal(str(quote.overnight_change_ratio)) / Decimal("100")) if quote.overnight_change_ratio is not None else None,
                    "ext_price": str(quote.extended_price) if quote.extended_price is not None else None,
                    "ext_change_ratio": str(Decimal(str(quote.extended_change_ratio)) / Decimal("100")) if quote.extended_change_ratio is not None else None,
                })
        return _FakeResponse(rows)


class _FakeDataClient:
    def __init__(self, rows, quotes: dict[str, Quote]) -> None:
        self.screener = _FakeScreener(rows)
        self.market_data = _FakeMarketData(quotes)


def _broker(rows, quotes) -> WebullSandboxBroker:
    session = WebullSdkSession(
        trade_client=None,
        data_client=_FakeDataClient(rows, quotes),
        account_id="cfg-1",
    )
    return WebullSandboxBroker(session=session)


def _row(symbol: str, price: float, change_ratio: float, volume: int, rel_vol: float, low: float, high: float):
    return {
        "symbol": symbol,
        "price": str(price),
        "close": str(price),
        "change_ratio": change_ratio,
        "volume": str(volume),
        "relative_volume_10d": str(rel_vol),
        "low": str(low),
        "high": str(high),
    }


def test_screener_row_to_snapshot_converts_ratio_to_percent() -> None:
    snapshot = screener_row_to_snapshot(_row("GOW", 3.18, 1.98, 500_000, 2.5, 2.80, 3.40))

    assert snapshot.symbol == "GOW"
    assert snapshot.price == 3.18
    assert snapshot.change_percent == 198.0
    assert snapshot.volume == 500_000
    assert snapshot.average_volume == 200_000
    assert snapshot.relative_volume == 2.5
    assert snapshot.day_low == 2.80
    assert snapshot.day_high == 3.40


def test_account_price_priority_discovers_stocks_above_twenty_dollars():
    rows = [_row("HIGH", 300, 0.05, 500_000, 2.5, 290, 310)]
    broker = _broker(rows, {"HIGH": Quote("HIGH", Decimal("299.99"), Decimal("300.01"), Decimal("300"))})
    assert auto_screen_snapshots(broker, BotConfig()) == []
    result = auto_screen_snapshots(broker, BotConfig(account_price_priority=True))
    assert result[0].symbol == "HIGH"


def test_discovery_only_enriches_symbols_within_current_buying_power(monkeypatch):
    from god_help_tradebot import autoscreen
    from god_help_tradebot.config import regular_session_strategy

    rows = [_row("PENNY", 0.5, 0.06, 500_000, 2.5, 0.4, 0.6),
            _row("LOW", 1, 0.06, 500_000, 2.5, 0.8, 1.1), _row("HIGH", 20, 0.12, 700_000, 4, 18, 21),
            _row("ABOVE", 81, 0.12, 700_000, 4, 70, 90)]
    broker = _broker(rows, {})
    batches = []
    monkeypatch.setattr(autoscreen, "enrich_with_quotes",
                        lambda broker, selected: batches.append([s.symbol for s in selected]) or selected)
    for power in (1, 81, 0.99):
        autoscreen.discover_market_snapshots(broker, regular_session_strategy(BotConfig()),
                                             allow_shorts=True, buying_power=power)
    assert batches == [["LOW"], ["HIGH", "LOW"]]  # insufficient for even LOW: no quote request


def test_screener_row_to_snapshot_rejects_bad_rows() -> None:
    assert screener_row_to_snapshot({"symbol": "", "price": "1.0"}) is None
    assert screener_row_to_snapshot(_row("GOW", 0, 1.0, 1, 1.0, 0.9, 1.1)) is None


@pytest.mark.parametrize("bad", [
    {"volume": "nan"}, {"volume": "infinity"}, {"open": True}, {"change_ratio": "nan"},
    {"relative_volume_10d": "1e-320"}, {"low": 3.5}, {"change_ratio": "unavailable"},
])
def test_malformed_row_cannot_abort_scan_or_enter_weakest_ranking(bad):
    row = _row("GOOD", 3.18, 0.10, 500_000, 2.5, 2.80, 3.40)
    broker = _broker([{**row, **bad, "symbol": "BAD"}, row], {
        "GOOD": Quote("GOOD", Decimal("3.17"), Decimal("3.19"), Decimal("3.18")),
    })
    assert screener_row_to_snapshot({**row, **bad}) is None
    assert [s.symbol for s in auto_screen_snapshots(broker)] == ["GOOD"]


def test_premarket_roster_uses_current_range_and_volume_for_duplicate_symbols(monkeypatch):
    from datetime import datetime
    from god_help_tradebot import autoscreen
    from god_help_tradebot.schedule import EASTERN

    old = _row("TURN", 5, -0.07, 300_000, 1, 4, 6)
    fresh = _row("TURN", 7, 0.12, 200_000, 4, 6, 8)
    broker = _broker([old], {"TURN": Quote("TURN", Decimal("6.99"), Decimal("7"), Decimal("7"))})
    monkeypatch.setattr(autoscreen, "fetch_top_gainers",
                        lambda broker, limit, rank_type: [fresh if rank_type == "PRE_MARKET" else old])
    result = autoscreen.discover_market_snapshots(broker, BotConfig(daily_peak_mode=True), allow_shorts=True,
                                                  now=datetime(2026, 12, 3, 5, tzinfo=EASTERN))
    pick, = result.snapshots
    assert (pick.day_low, pick.day_high, pick.relative_volume, pick.change_percent) == (6, 8, 4, 12)


def test_fetch_top_gainers_returns_rows_from_broker() -> None:
    rows = [_row("GOW", 3.18, 1.98, 500_000, 2.5, 2.80, 3.40)]
    broker = _broker(rows, {})

    assert fetch_top_gainers(broker, limit=10) == rows


def test_enrich_with_quotes_replaces_placeholder_bid_ask() -> None:
    quote = Quote(
        "GOW", Decimal("3.10"), Decimal("3.12"), Decimal("3.11"),
        overnight_price=Decimal("3.08"), overnight_change_ratio=Decimal("8"),
        extended_price=Decimal("3.13"), extended_change_ratio=Decimal("10"),
    )
    broker = _broker([], {"GOW": quote})
    row = _row("GOW", 3.18, 1.98, 500_000, 2.5, 2.80, 3.40)
    snapshot = screener_row_to_snapshot({**row, "open": "3.05", "pre_close": "2.90"})

    enriched = enrich_with_quotes(broker, [snapshot])

    assert enriched[0].bid == 3.10
    assert enriched[0].ask == 3.12
    assert enriched[0].overnight_price == 3.08
    assert enriched[0].overnight_change_ratio == 8.0
    assert enriched[0].extended_price == 3.13
    assert enriched[0].extended_change_ratio == 10.0
    assert enriched[0].open_price == 3.05
    assert enriched[0].previous_close == 2.90


def test_enrich_with_quotes_drops_symbols_without_quotes() -> None:
    broker = _broker([], {})
    snapshot = screener_row_to_snapshot(_row("GOW", 3.18, 1.98, 500_000, 2.5, 2.80, 3.40))

    assert enrich_with_quotes(broker, [snapshot]) == []


def test_enrich_with_quotes_can_keep_screener_price_fallback_when_enabled() -> None:
    broker = _broker([], {})
    snapshot = screener_row_to_snapshot(_row("GOW", 3.18, 1.98, 500_000, 2.5, 2.80, 3.40))

    enriched = enrich_with_quotes(broker, [snapshot], allow_price_fallback=True)

    assert len(enriched) == 1
    assert enriched[0].price == 3.18
    assert enriched[0].bid == 3.18
    assert enriched[0].ask == 3.18
    assert enriched[0].live_quote_available is False


def test_core_discovery_uses_screener_price_without_requesting_quotes() -> None:
    from god_help_tradebot.autoscreen import discover_market_snapshots

    row = _row("GOW", 3.18, 0.10, 500_000, 2.5, 2.80, 3.40)
    broker = _broker([row], {})

    result = discover_market_snapshots(
        broker, BotConfig(min_change_percent=2.0), allow_shorts=False, allow_price_fallback=True,
    )

    assert [snapshot.symbol for snapshot in result.snapshots] == ["GOW"]
    assert result.snapshots[0].price == 3.18
    assert result.snapshots[0].live_quote_available is False
    assert broker.session.data_client.market_data.batch_calls == 0


def test_invalid_symbol_does_not_discard_valid_members_of_quote_batch():
    quotes = {
        "GOOD1": Quote("GOOD1", Decimal("2.00"), Decimal("2.01"), Decimal("2.00")),
        "GOOD2": Quote("GOOD2", Decimal("3.00"), Decimal("3.01"), Decimal("3.00")),
    }
    broker = _broker([], quotes)
    calls = []

    def get_latest_quotes(symbols):
        calls.append(list(symbols))
        if "BAD" in symbols:
            raise _InvalidSymbolError("INVALID_SYMBOL: The symbols does not exist in the category. [BAD].")
        return {symbol: quotes[symbol] for symbol in symbols if symbol in quotes}

    broker.get_latest_quotes = get_latest_quotes
    snapshots = [screener_row_to_snapshot(_row(symbol, price, 0.05, 500_000, 2.5, price * 0.9, price * 1.1))
                 for symbol, price in (("GOOD1", 2.0), ("BAD", 2.5), ("GOOD2", 3.0))]
    enriched = enrich_with_quotes(broker, snapshots)
    assert [snapshot.symbol for snapshot in enriched] == ["GOOD1", "GOOD2"]
    assert calls == [["GOOD1", "BAD", "GOOD2"], ["GOOD1", "GOOD2"]]
    assert broker._invalid_quote_symbols == {"BAD"}


def test_rate_limit_aborts_quote_batches_for_backoff():
    class RateLimitError(RuntimeError):
        http_status = 429

    broker = _broker([], {})
    calls = []

    def limited(symbols):
        calls.append(list(symbols))
        raise RateLimitError("TOO_MANY_REQUESTS")

    broker.get_latest_quotes = limited
    snapshots = [screener_row_to_snapshot(_row("GOOD", 2.0, 0.05, 500_000, 2.5, 1.9, 2.1))]
    with pytest.raises(RateLimitError):
        enrich_with_quotes(broker, snapshots)
    assert len(calls) == 1


def test_invalid_symbol_retries_are_limited_to_one_per_batch():
    broker = _broker([], {})
    calls = []

    def get_latest_quotes(symbols):
        calls.append(list(symbols))
        raise _InvalidSymbolError(
            f"INVALID_SYMBOL: The symbols does not exist in the category. [{symbols[0]}]."
        )

    broker.get_latest_quotes = get_latest_quotes
    snapshots = [
        screener_row_to_snapshot(_row(f"BAD{index}", 2.0, 0.05, 500_000, 2.5, 1.9, 2.1))
        for index in range(400)
    ]

    assert enrich_with_quotes(broker, snapshots) == []
    assert len(calls) == 8
    assert all(len(batch) <= 100 for batch in calls)


def test_auto_screen_filters_price_and_change_before_enrichment() -> None:
    rows = [
        _row("TOOEXPENSIVE", 20.01, 1.0, 500_000, 2.5, 19.0, 21.0),
        _row("TOOCHEAP", 0.99, 1.0, 500_000, 2.5, 0.90, 1.05),
        _row("TOOLITTLEMOVE", 2.00, 0.01, 500_000, 2.5, 1.90, 2.10),
        _row("GOW", 3.18, 0.10, 500_000, 2.5, 2.80, 3.40),
    ]
    quote = Quote("GOW", Decimal("3.10"), Decimal("3.12"), Decimal("3.11"))
    broker = _broker(rows, {"GOW": quote})
    config = BotConfig(min_change_percent=2.0)

    snapshots = auto_screen_snapshots(broker, config)

    assert [s.symbol for s in snapshots] == ["GOW"]
    assert snapshots[0].bid == 3.10


def test_auto_screen_enriches_in_one_batched_quote_call() -> None:
    rows = [
        _row("GOW", 3.18, 0.10, 500_000, 2.5, 2.80, 3.40),
        _row("TNON", 4.09, 0.05, 900_000, 3.0, 3.80, 4.30),
    ]
    quotes = {
        "GOW": Quote("GOW", Decimal("3.10"), Decimal("3.12"), Decimal("3.11")),
        "TNON": Quote("TNON", Decimal("4.05"), Decimal("4.07"), Decimal("4.06")),
    }
    broker = _broker(rows, quotes)
    config = BotConfig(max_symbol_price=10.0, min_change_percent=2.0)

    snapshots = auto_screen_snapshots(broker, config)

    assert [s.symbol for s in snapshots] == ["GOW", "TNON"]
    assert broker.session.data_client.market_data.batch_calls == 1
