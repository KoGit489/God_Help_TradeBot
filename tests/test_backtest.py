from decimal import Decimal

from god_help_tradebot import BotConfig
from god_help_tradebot.backtest import load_timeline, run_backtest


def _snap(symbol, price, day_low, day_high):
    return {
        "symbol": symbol, "price": price, "change_percent": 5.0,
        "volume": 500_000, "average_volume": 100_000,
        "bid": price - 0.01, "ask": price + 0.01,
        "day_low": day_low, "day_high": day_high,
    }


def _quote(symbol, bid, ask, last):
    return {"symbol": symbol, "bid": bid, "ask": ask, "last": last}


def _timeline_winning_long() -> list[dict]:
    # Patient limit rests at 2.995 (bid + 25% of spread); the rally never comes
    # back to it, so after 2 polls the loop chases at market (fills at 3.01),
    # then price rallies past the 3.90 target (30% above the 3.00 decision).
    return [
        {"time": "2026-10-07T10:00:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:05:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:10:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        # Chase market order fills on this step's quote.
        {"time": "2026-10-07T10:15:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:20:00-04:00",
         "snapshots": [_snap("GOW", 3.50, 2.80, 3.60)],
         "quotes": [_quote("GOW", 3.49, 3.51, 3.50)]},
        {"time": "2026-10-07T10:25:00-04:00",
         "snapshots": [_snap("GOW", 3.95, 2.80, 4.00)],
         "quotes": [_quote("GOW", 3.95, 3.96, 3.95)]},
        # Final step fills the take-profit order placed in the previous step.
        {"time": "2026-10-07T10:30:00-04:00",
         "snapshots": [_snap("GOW", 3.95, 2.80, 4.00)],
         "quotes": [_quote("GOW", 3.95, 3.96, 3.95)]},
    ]


def _timeline_losing_long() -> list[dict]:
    # The dip at 10:05 drops INTO the patient limit: filled at 2.76, bracket
    # re-anchors (stop 2.484). Price slides through it and the stop exits.
    return [
        {"time": "2026-10-07T10:00:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:05:00-04:00",
         "snapshots": [_snap("GOW", 2.75, 2.70, 3.20)],
         "quotes": [_quote("GOW", 2.75, 2.76, 2.75)]},
        {"time": "2026-10-07T10:10:00-04:00",
         "snapshots": [_snap("GOW", 2.60, 2.50, 3.20)],
         "quotes": [_quote("GOW", 2.60, 2.61, 2.60)]},
        {"time": "2026-10-07T10:15:00-04:00",
         "snapshots": [_snap("GOW", 2.45, 2.40, 3.20)],
         "quotes": [_quote("GOW", 2.45, 2.46, 2.45)]},
        # Final step fills the stop-exit order placed in the previous step.
        {"time": "2026-10-07T10:20:00-04:00",
         "snapshots": [_snap("GOW", 2.45, 2.40, 3.20)],
         "quotes": [_quote("GOW", 2.45, 2.46, 2.45)]},
    ]


def test_backtest_reports_a_winning_long_trade() -> None:
    result = run_backtest(_timeline_winning_long(), BotConfig(allow_fallback=False))

    assert result.total_trades == 1
    assert result.wins == 1
    assert result.losses == 0
    assert result.win_rate == 1.0
    assert result.realized_pnl > 0
    assert result.trades[0].side == "long"


def test_backtest_reports_a_losing_long_trade() -> None:
    result = run_backtest(_timeline_losing_long(), BotConfig(allow_fallback=False))

    assert result.total_trades == 1
    assert result.losses == 1
    assert result.realized_pnl < 0


def test_backtest_no_trades_when_nothing_qualifies(tmp_path) -> None:
    empty = tmp_path / "t.json"
    empty.write_text('{"steps": []}', encoding="utf-8")

    result = run_backtest(load_timeline(empty), BotConfig(allow_fallback=False))

    assert result.total_trades == 0
    assert result.win_rate == 0.0


def test_full_allocation_backtest_counts_chunks_as_one_trade(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    timeline = []
    # The scan arms at 09:25 and the order goes out at the 09:30 open.
    for index, price in enumerate((3,) * 8 + (4, 3.95, 3.90, 3.90, 3.90)):
        stamp = f"2026-10-07T09:{25 + index:02d}:00-04:00"
        timeline.append({"time": stamp, "quotes": [{**_quote("GOW", price, price, price),
                                                    "ask_volume": 1000, "bid_volume": 1000, "asof": stamp}],
                         "snapshots": [_snap("GOW", 3, 2.8, 3.2)] if index < 8 else []})
        timeline.append({"time": stamp, "confirmations": {"GOW": {side: {"passed": True, "score": .9, "signals_present": 3, "asof": stamp}
                                                                 for side in ("bullish", "bearish")}}})
    for second in (0, 5):
        stamp = f"2026-10-07T15:59:{second:02d}-04:00"
        timeline.append({"time": stamp, "quotes": [{**_quote("GOW", 3.90, 3.90, 3.90),
                                                    "ask_volume": 1000, "bid_volume": 1000, "asof": stamp}]})
    result = run_backtest(timeline, starting_cash=300)
    assert result.total_trades == result.wins == 1
    # A 98-share CORE market chunk (2% headroom on $300 at $3.00) plus a 1-share tail count as one trade.
    assert result.trades[0].quantity == 99
    assert result.realized_pnl == Decimal("89.10")
    assert not result.open_exposure
    for step in timeline:
        for quote in step.get("quotes", []):
            del quote["ask_volume"]
    assert run_backtest(timeline, starting_cash=300).total_trades == 0
    assert not list(tmp_path.iterdir())
