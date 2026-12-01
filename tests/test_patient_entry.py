"""Patient limit entries, the chase, and the prepop fast trigger."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace

from god_help_tradebot import BotConfig, MonitorLoop, PaperBroker, Quote
from god_help_tradebot.paper import OrderType
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot
from god_help_tradebot.broker import WebullSandboxBroker, _quote_from_snapshot
from god_help_tradebot.monitor import LoopSummary


def test_webull_entry_allows_missing_depth_but_keeps_price_validation() -> None:
    record = {"symbol": "TEST_SYMBOL", "price": "0.25", "bid": "0.249", "ask": "0.25"}
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.get_latest_quote = lambda symbol: _quote_from_snapshot(record)
    loop = MonitorLoop(broker, now_provider=_open_now)
    summary = LoopSummary()

    assert loop._spread_ok_at_entry("TEST_SYMBOL", summary)
    assert loop._entry_quote.bid_volume is None

    record.update(bid_volume="100", ask_volume="200")
    assert loop._spread_ok_at_entry("TEST_SYMBOL", summary)
    assert loop._entry_quote.bid_volume == Decimal("100")
    record["bid_volume"] = "0"
    assert loop._spread_ok_at_entry("TEST_SYMBOL", summary)

    record["bid"] = "0"
    assert not loop._spread_ok_at_entry("TEST_SYMBOL", summary)
    assert summary.events[-1].kind == "quote_rejected"


def _open_now() -> datetime:
    return datetime(2026, 10, 7, 11, 0, tzinfo=EASTERN)


def _snap(symbol: str = "GOW", price: float = 3.0, change: float = 5.0) -> MarketSnapshot:
    return MarketSnapshot(
        symbol, price, change, 500_000, 100_000,
        price - 0.01, price + 0.01, price * 0.9, price * 1.1,
    )


def _prepop_snap(symbol: str = "QUIET") -> MarketSnapshot:
    # Quiet coil: +1.5% change, 9x relative volume, mid-range — pure pre-pop.
    return MarketSnapshot(symbol, 2.50, 1.5, 900_000, 100_000, 2.49, 2.51, 2.45, 2.55)


def _broker_with_quote(symbol: str = "GOW", bid: str = "2.99", ask: str = "3.01") -> PaperBroker:
    broker = PaperBroker(10_000)
    broker.last_quotes[symbol] = Quote(symbol, Decimal(bid), Decimal(ask), Decimal(bid))
    return broker


def _always_pass(symbol: str) -> SimpleNamespace:
    return SimpleNamespace(score=0.9, passed=True, signals_present=3)


# --- Patient limit entries ---------------------------------------------------


def test_entry_submits_market_order_without_limit_price() -> None:
    broker = _broker_with_quote()
    loop = MonitorLoop(
        broker,
        snapshot_provider=lambda: [_snap()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    entry = summary.entries[0]
    assert entry.order_type is OrderType.MARKET
    assert entry.limit_price is None
    assert entry.status.value == "OPEN"


def test_unfilled_market_entry_is_not_duplicated() -> None:
    broker = _broker_with_quote()
    loop = MonitorLoop(
        broker,
        snapshot_provider=lambda: [_snap()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()
    summary = loop.run_once(summary)
    assert not any(e.kind == "entry_chase" for e in summary.events)

    summary = loop.run_once(summary)

    assert not any(e.kind == "entry_chase" for e in summary.events)
    assert any(e.kind == "entry_wait" for e in summary.events)
    assert len(summary.entries) == 1
    assert summary.entries[-1].order_type is OrderType.MARKET


def test_pending_limit_is_canceled_at_the_flatten_cutoff() -> None:
    broker = _broker_with_quote()
    state = {"now": _open_now()}
    loop = MonitorLoop(
        broker,
        snapshot_provider=lambda: [_snap()],
        now_provider=lambda: state["now"],
        allow_entries=True,
        flatten_before_close=True,
    )

    summary = loop.run_once()  # patient limit resting
    state["now"] = datetime(2026, 10, 7, 15, 59, 30, tzinfo=EASTERN)
    loop.run_once(summary)

    assert any(e.kind == "entry_canceled" for e in summary.events)
    assert loop._pending_limit is None
    assert loop._pending_entry is None
    assert "GOW" not in loop.exit_plans


# --- Prepop fast trigger -------------------------------------------------------


def test_prepop_enters_on_a_single_confirmation() -> None:
    broker = _broker_with_quote("QUIET", "2.49", "2.51")
    loop = MonitorLoop(
        broker,
        BotConfig(require_double_confirmation=True),
        confirmation=_always_pass,
        snapshot_provider=lambda: [_prepop_snap()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries and summary.entries[0].symbol == "QUIET"
    assert not any(e.kind == "confirmation_pending" for e in summary.events)


def test_momentum_still_requires_double_confirmation() -> None:
    broker = _broker_with_quote()
    loop = MonitorLoop(
        broker,
        BotConfig(require_double_confirmation=True, allow_fallback=False),
        confirmation=_always_pass,
        snapshot_provider=lambda: [_snap()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    first = loop.run_once()
    assert not first.entries
    assert any(e.kind == "confirmation_pending" for e in first.events)

    second = loop.run_once(first)
    assert second.entries and second.entries[0].symbol == "GOW"


# --- Prepop leads the ranking ---------------------------------------------------


def test_prepop_beats_momentum_in_selection_order() -> None:
    broker = PaperBroker(10_000)
    broker.last_quotes["QUIET"] = Quote("QUIET", Decimal("2.49"), Decimal("2.51"), Decimal("2.50"))
    loop = MonitorLoop(
        broker,
        snapshot_provider=lambda: [_snap("FAST", 3.0, 15.0), _prepop_snap()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries[0].symbol == "QUIET"
    assert "[prepop]" in summary.events[0].detail


def test_pending_genuine_confirmation_does_not_trigger_paradox() -> None:
    loop = MonitorLoop(
        _broker_with_quote(), BotConfig(allow_shorts=True),
        confirmation=_always_pass, snapshot_provider=lambda: [_snap()],
        now_provider=_open_now, allow_entries=True, flatten_before_close=False,
    )
    first = loop.run_once()
    assert not first.entries
    assert not any(event.kind == "paradox_fallback" for event in first.events)
    second = loop.run_once(first)
    assert second.entries[0].side.value == "BUY"


def test_two_profiles_in_one_poll_do_not_complete_double_confirmation() -> None:
    loop = MonitorLoop(
        _broker_with_quote(), BotConfig(allow_shorts=True, prepop_fast_trigger=False),
        confirmation=_always_pass, snapshot_provider=lambda: [_snap(change=3.0)],
        now_provider=_open_now, allow_entries=True, flatten_before_close=False,
    )
    first = loop.run_once()
    assert not first.entries
    assert any(e.kind == "confirmation_pending" for e in first.events)
    assert loop.run_once().entries[0].side.value == "BUY"


def test_budget_exhaustion_is_not_a_failed_signal() -> None:
    calls = []

    def reject(symbol):
        calls.append(symbol)
        return SimpleNamespace(score=0.1, passed=False, signals_present=3)

    loop = MonitorLoop(
        _broker_with_quote(), BotConfig(allow_shorts=True, max_confirmations_per_cycle=1),
        confirmation=reject,
        snapshot_provider=lambda: [_snap("FIRST"), _snap("SECOND")],
        now_provider=_open_now, allow_entries=True, flatten_before_close=False,
    )
    result = loop.run_once()
    assert not result.entries
    assert any(event.kind == "confirmation_budget" for event in result.events)
    assert not any(event.kind == "paradox_fallback" for event in result.events)
    loop.run_once(result)
    assert calls == ["FIRST", "SECOND"]
    assert len(result.entries) == 1 and result.entries[0].side.value == "SHORT"
    assert any(event.kind == "fallback_entry" for event in result.events)


def test_deferred_main_candidate_gets_both_confirmations_before_fallback() -> None:
    calls = []

    def confirm(symbol):
        calls.append(symbol)
        return SimpleNamespace(score=0.9 if symbol == "SECOND" else 0.1,
                               passed=symbol == "SECOND", signals_present=3)

    loop = MonitorLoop(
        _broker_with_quote(), BotConfig(allow_shorts=True, max_confirmations_per_cycle=1),
        confirmation=confirm, snapshot_provider=lambda: [_snap("FIRST"), _snap("SECOND")],
        now_provider=_open_now, allow_entries=True, flatten_before_close=False,
    )
    result = loop.run_once()
    loop.run_once(result)
    assert not result.entries
    loop.run_once(result)
    assert calls == ["FIRST", "SECOND", "SECOND"]
    assert [(order.symbol, order.side.value) for order in result.entries] == [("SECOND", "BUY")]
    assert not any(event.kind == "fallback_entry_candidate" for event in result.events)


def test_rotating_rankings_cannot_starve_fallback_or_invert_an_unchecked_main() -> None:
    from dataclasses import replace

    calls = []

    def reject(symbol):
        calls.append(symbol)
        return SimpleNamespace(score=0.1, passed=False, signals_present=3)

    snapshots = [_snap("FIRST"), _snap("SECOND")]
    loop = MonitorLoop(
        _broker_with_quote(), BotConfig(allow_shorts=True, max_confirmations_per_cycle=1),
        confirmation=reject, snapshot_provider=lambda: snapshots,
        now_provider=_open_now, allow_entries=True, flatten_before_close=False,
    )
    result = loop.run_once()
    # A weaker but still main-ranked new read must not be faded before examination.
    snapshots[:] = [_snap("SECOND"), replace(_snap("NEW"), volume=210_000)]
    loop.run_once(result)
    assert calls == ["FIRST", "SECOND"]
    assert [(order.symbol, order.side.value) for order in result.entries] == [("SECOND", "SHORT")]
