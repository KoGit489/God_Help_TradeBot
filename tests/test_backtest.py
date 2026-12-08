import json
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


def test_observed_replay_enters_later_fallback_after_untradeable_open(tmp_path):
    from god_help_tradebot.backtest import ExecutionStress, run_research_backtest

    def step(time, bid, ask, change=None):
        stamp = f"2026-12-07T{time}-05:00"
        row = {"time": stamp, "quotes": [{**_quote("LATE", bid, ask, (bid + ask) / 2),
                                          "bid_volume": 100, "ask_volume": 100, "asof": stamp}]}
        if change is not None:
            row["snapshots"] = [{**_snap("LATE", 10, 9.9, 11), "change_percent": change}]
        return row

    tape = [step("09:30:00", 9, 11, -1), step("10:15:00", 9.99, 10, -10),
            step("10:15:05", 10.01, 10.02), step("15:59:00", 10, 10.01), step("15:59:05", 10, 10.01)]
    result = run_research_backtest(tape, BotConfig(), tmp_path, ExecutionStress(slippage_bps=0, fee_per_share=0),
                                   starting_cash=10.03)
    trade, = json.loads((tmp_path / "execution.json").read_text())["trades"]
    assert trade["fallback"] and trade["direction"] == "long" and trade["research_intent"] == tape[1]["time"]
    assert trade["entry_quantity"] == 1 and Decimal(trade["entry_notional"]) == Decimal("10.02")
    assert trade["last_exit_fill_at"] == tape[-1]["time"]
    assert not result["errors"] and not result["missing_signals"] and not result["open_exposure"]
    assert result["entry_limits"]["fallback"] == {"submitted": 1, "any_fill": 1, "fully_filled": 1}
    assert result["entry_limits"]["main"]["submitted"] == 0
    pending = run_research_backtest(tape[:2], BotConfig(), tmp_path / "before_fill", starting_cash=10.03)
    assert pending["entry_limits"]["fallback"] == {"submitted": 1, "any_fill": 0, "fully_filled": 0}


def test_more_idle_replay_polls_do_not_cause_more_ledger_writes(tmp_path, monkeypatch):
    from god_help_tradebot.backtest import run_research_backtest
    from god_help_tradebot.state import EquityPerformanceStore

    writes = []
    save = EquityPerformanceStore.save

    def counted(store):
        writes.append(store.path.parent.name)
        save(store)

    monkeypatch.setattr(EquityPerformanceStore, "save", counted)
    tape = [{"time": f"2026-12-07T10:00:{second:02d}-05:00"} for second in range(60)]
    for label, timeline in (("short", tape[:1]), ("long", tape)):
        result = run_research_backtest(timeline, BotConfig(), tmp_path / label)
        assert not result["trades"] and not result["errors"] and (tmp_path / label / "execution.json").exists()
    assert writes.count("short") == writes.count("long")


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
    # A 99-share limit at $3.02, filled at $3.00, plus the affordable one-share tail.
    assert result.trades[0].quantity == 100
    assert result.realized_pnl == Decimal("90.00")
    assert not result.open_exposure
    for step in timeline:
        for quote in step.get("quotes", []):
            del quote["ask_volume"]
    assert run_backtest(timeline, starting_cash=300).total_trades == 0
    assert not list(tmp_path.iterdir())
