"""Paradox fallback: low-conviction fallback reads trade the OPPOSITE direction."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from god_help_tradebot import BotConfig, MonitorLoop, PaperBroker
from god_help_tradebot.broker import WebullSandboxBroker
from god_help_tradebot.paper import OrderSide, OrderType, Quote
from decimal import Decimal
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot


def _open_now() -> datetime:
    return datetime(2026, 10, 7, 11, 0, tzinfo=EASTERN)


def _opening_minute() -> datetime:
    return datetime(2026, 10, 7, 9, 30, tzinfo=EASTERN)


def _snapshot(
    symbol: str,
    price: float,
    change_percent: float,
    relative_volume: float,
    day_low: float,
    day_high: float,
) -> MarketSnapshot:
    avg_volume = 100_000
    return MarketSnapshot(
        symbol=symbol,
        price=price,
        change_percent=change_percent,
        volume=int(avg_volume * relative_volume),
        average_volume=avg_volume,
        bid=price - 0.01,
        ask=price + 0.01,
        day_low=day_low,
        day_high=day_high,
    )


# Bullish fallback: +6% but only 1.5x rvol — fails the real gates (rvol >= 2),
# survives the relaxed fallback screen.
def _bullish_fallback() -> MarketSnapshot:
    return _snapshot("ODDS", 4.00, change_percent=6.0, relative_volume=1.5, day_low=3.90, day_high=4.20)


# Bearish fallback: -6% but only 1.5x rvol, pinned near the low — fails the real
# loser gates (rvol >= 2), survives the relaxed bearish fallback screen.
def _bearish_fallback() -> MarketSnapshot:
    return _snapshot("BUMR", 4.00, change_percent=-6.0, relative_volume=1.5, day_low=3.90, day_high=4.30)


def _reach_ready(snapshot: MarketSnapshot, **reach) -> MarketSnapshot:
    """Same-day evidence that `snapshot` already moves like a +30% stock: the timed main tier's entry gate."""
    from dataclasses import replace
    import recorded_days as rd
    return replace(snapshot, **rd.reach_fields(_opening_minute().date(), **reach))


# The same read direction must be handled differently by main and by inverse fallback.
TIMED_TIERS = [(False, False), (False, True), (True, False), (True, True)]


def test_research_watch_balances_distinct_symbols_without_reordering_live_work():
    work = [("A", "prepop"), ("A", "momentum"), ("B", "momentum"), ("C", "prepop"), ("D", "fade")]
    assert MonitorLoop._research_cohort(work) == [work[0], work[4], work[2]]
    assert MonitorLoop._research_cohort(work[::-1]) == [work[4], work[3], work[2]]
    assert MonitorLoop._research_cohort([]) == []


@pytest.mark.parametrize("side", ["bullish", "bearish"])
def test_neutral_or_unverifiable_confirmation_cannot_pass_main(side, tmp_path):
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore
    for report in (SimpleNamespace(score=.5, passed=True, signals_present=5), SimpleNamespace(score=.9, passed=True)):
        loop = MonitorLoop(PaperBroker(1000), regular_session_strategy(BotConfig()), now_provider=_opening_minute,
                           confirmation=lambda _: report, performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "paper"))
        assert not loop._passes_confirmation("A", LoopSummary(), direction=side, fast=True)


@pytest.mark.parametrize("short", [True, False])
@pytest.mark.parametrize("last_check", [True, False])
def test_main_rechecks_direction_at_submission_without_limiting_the_spread(tmp_path, short, last_check):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_opening_minute,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "paper"))
    row = _snapshot("TEST", 10, -7 if short else 7, 8, 10 if short else 9, 11 if short else 10)
    pick = loop._ranked_profiles([_reach_ready(replace(row, open_price=10))])[0]
    loop._entry_quote = Quote("TEST", Decimal(8), Decimal(12), Decimal(10))
    assert loop._direction_still_valid(pick, LoopSummary())
    reversal = Quote("TEST", *[Decimal(11 if short else 9)] * 3)
    quotes = iter([loop._entry_quote, reversal] if last_check else [reversal])
    broker.get_latest_quote = lambda _: next(quotes)
    summary = LoopSummary()
    loop._enter((pick, False), summary)
    assert any(event.kind == "direction_reversed" for event in summary.events) and not broker.orders


def test_highest_score_priority_overrides_price_and_profile_priority(monkeypatch):
    import god_help_tradebot.monitor as monitor
    from god_help_tradebot.screen import RankedCandidate

    low = _snapshot("LOW", 4, 6, 3, 3.9, 4.3)
    high = _snapshot("HIGH", 300, 6, 3, 290, 310)
    monkeypatch.setattr(monitor, "screen_candidates", lambda *args: [RankedCandidate(low, 0.9)])
    monkeypatch.setattr(monitor, "screen_prepop_candidates", lambda *args: [RankedCandidate(high, 0.5)])
    loop = MonitorLoop(PaperBroker(1000), BotConfig(account_price_priority=True, highest_score_priority=True))
    assert loop._ranked_profiles([low, high])[0].candidate.snapshot.symbol == "LOW"


def test_price_priority_selects_highest_affordable_qualified_stock(monkeypatch):
    from god_help_tradebot.monitor import LoopSummary

    broker = PaperBroker(1_000)
    broker.get_buying_power = lambda: Decimal("1000")
    loop = MonitorLoop(broker, BotConfig(account_price_priority=True), now_provider=_open_now)
    monkeypatch.setattr(loop, "_passes_confirmation", lambda *args, **kwargs: True)
    snapshots = [
        _snapshot("LOW", 4, 6, 3, 3.9, 4.3),
        _snapshot("HIGH", 300, 6, 3, 290, 310),
        _snapshot("UNAFFORDABLE", 1100, 6, 3, 1090, 1110),
    ]
    selected = loop._select_candidate(snapshots, LoopSummary())
    assert selected[0].candidate.snapshot.symbol == "HIGH"
    assert selected[1] is False
    broker.get_buying_power = lambda: None
    assert loop._select_candidate(snapshots, LoopSummary()) is None


@pytest.mark.parametrize("fallback, bearish", TIMED_TIERS)
def test_regular_tiers_choose_by_read_then_affordability_and_refresh_balance(tmp_path, monkeypatch, fallback, bearish):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    config = regular_session_strategy(BotConfig(min_symbol_price=2, max_symbol_price=5))
    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    loop = MonitorLoop(broker, config, now_provider=_open_now if fallback else _opening_minute,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test"))
    monkeypatch.setattr(loop, "_passes_confirmation", lambda *args, **kwargs: True)
    price = 6
    snapshots = []
    for symbol, scale, volume in (("BEST", 2, 8),
                                  ("NEXT", 1, 5),
                                  ("CHEAPER", 0.25, 3),
                                  ("PRICIER", 2.5, 0.50 if fallback else 2.5),
                                  ("PENNY", 0.1, 0.1 if fallback else 15),
                                  ("EXPENSIVE", 4, 0.1 if fallback else 15)):
        value = price * scale
        change = (1 if fallback else 6) * (-1 if bearish else 1)
        read = _snapshot(symbol, value, change, volume, value if bearish else value * 0.94,
                         value * 1.06 if bearish else value)
        read = replace(read, bid=value, ask=value)
        snapshots.append(read if fallback else _reach_ready(read))
        broker.last_quotes[symbol] = Quote(symbol, Decimal(str(value)), Decimal(str(value)), Decimal(str(value)))

    for power, expected in ((1000, "BEST"), (price * 1.5, "NEXT"), (price * 0.6, "CHEAPER")):
        broker.cash = Decimal(str(power))
        selected, is_fallback = loop._select_candidate(snapshots, LoopSummary())
        assert (selected.candidate.snapshot.symbol, is_fallback) == (expected, fallback)
        assert selected.profile == (("fallback_participation_short" if bearish else "fallback_participation_long") if fallback else ("loser" if bearish else "momentum"))
    for power in (Decimal("0"), Decimal("NaN"), None):
        broker.get_buying_power = lambda: power
        summary = LoopSummary()
        assert loop._select_candidate(snapshots, summary) is None
        assert summary.events[-1].kind == "sizing_blocked"


@pytest.mark.parametrize("fallback", [False, True])
def test_regular_tiers_skip_a_pick_whose_live_quote_became_unaffordable(tmp_path, monkeypatch, fallback):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(10)
    broker.get_buying_power = lambda: broker.cash
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_open_now if fallback else _opening_minute,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test"))
    monkeypatch.setattr(loop, "_passes_confirmation", lambda *args, **kwargs: True)
    snapshots = [
        replace(_snapshot("BEST", 9, 6, 8, 8.4, 9), bid=9, ask=9),
        replace(_snapshot("NEXT", 8, 6, 1 if fallback else 4, 7.5, 8), bid=8, ask=8),
    ]
    if not fallback:
        snapshots = [_reach_ready(snapshot) for snapshot in snapshots]
    broker.last_quotes["BEST"] = Quote("BEST", Decimal("10.1"), Decimal("10.1"), Decimal("10.1"))
    broker.last_quotes["NEXT"] = Quote("NEXT", Decimal("8"), Decimal("8"), Decimal("8"))
    chosen, is_fallback = loop._select_candidate(snapshots, LoopSummary())
    assert (chosen.candidate.snapshot.symbol, is_fallback) == ("NEXT", fallback)


@pytest.mark.parametrize("fallback, bearish", TIMED_TIERS)
def test_regular_entry_refreshes_funds_again_at_submission(tmp_path, monkeypatch, fallback, bearish):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(1000)
    funds = iter([Decimal("100"), Decimal("60"), Decimal("10.30")])
    broker.get_buying_power = lambda: next(funds)
    quote = Quote("PICK", Decimal("10"), Decimal("10"), Decimal("10"))
    broker.last_quotes["PICK"] = quote
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "test")
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_open_now if fallback else _opening_minute,
                       performance_store=ledger)
    monkeypatch.setattr(loop, "_passes_confirmation", lambda *args, **kwargs: True)
    snapshot = replace(_snapshot("PICK", 10, -6 if bearish else 6, 1 if fallback else 5,
                                 10 if bearish else 9, 11 if bearish else 10), bid=10, ask=10)
    summary = LoopSummary()
    chosen = loop._select_candidate([snapshot if fallback else _reach_ready(snapshot)], summary)
    assert chosen is not None and chosen[1] is fallback
    loop._enter(chosen, summary)
    (order,) = summary.entries
    expected_short = bearish
    assert (order.side, order.quantity, order.order_type) == (
        OrderSide.SHORT if expected_short else OrderSide.BUY, 1, OrderType.MARKET)
    assert ledger.data["orders"][ledger.key(order)].get("fallback", False) == fallback
    assert next(funds, None) is None


@pytest.mark.parametrize("bearish, reach, main", [
    (False, {}, True),  # positive control: a reach-ready gainer is a main pick
    (False, None, False),  # no reach evidence never passes
    (False, dict(prior=24.9), False),
    (False, dict(premarket=29.9), False),
    (True, {}, True),
    (True, None, False),
    (True, dict(prior=24.9), False),
    (True, dict(premarket=29.9), False),
])
def test_both_main_directions_require_the_same_reach_evidence(tmp_path, monkeypatch, bearish, reach, main):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: broker.cash
    broker.last_quotes["PICK"] = Quote("PICK", *(Decimal("6"),) * 3)
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_opening_minute,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test"))
    monkeypatch.setattr(loop, "_passes_confirmation", lambda *args, **kwargs: True)
    read = replace(_snapshot("PICK", 6, -6 if bearish else 6, 8, 6 if bearish else 5.64, 6.36 if bearish else 6),
                   bid=6, ask=6)
    summary = LoopSummary()
    result = loop._select_candidate([read if reach is None else _reach_ready(read, **reach)], summary)
    gate, = (event.detail for event in summary.events if event.kind == "reach_gate")
    assert gate.startswith(f"{int(reach == {})} of 1 candidates pass the 30% range screen (measured {int(reach is not None)};")
    assert gate.endswith(f"{int(main)} main contenders")
    if main:
        chosen, is_fallback = result
        assert (is_fallback, chosen.profile) == (False, "loser" if bearish else "momentum")
    else:
        assert result is None  # the observation window cannot invert a failed opening read


@pytest.mark.parametrize("fallback, bearish", TIMED_TIERS)
def test_only_rejected_entry_gets_extra_time_and_restart_keeps_remaining_budget(tmp_path, monkeypatch, fallback, bearish):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.paper import OrderStatus
    from god_help_tradebot.runner import _poll_interval
    from god_help_tradebot.state import EquityPerformanceStore

    now = (_open_now() if fallback else _opening_minute()).replace(minute=32, second=59)
    config = regular_session_strategy(BotConfig())
    broker = PaperBroker(410020)
    broker.get_buying_power = lambda: Decimal("410020")  # delayed balance, even after fills
    quote = Quote("PICK", *(Decimal("2"),) * 3, asof=now)
    broker.process_quote(quote)
    attempts = []
    submit = broker.submit_order

    def limited(symbol, side, quantity, kind, **kwargs):
        nonlocal now
        if kind is OrderType.MARKET:
            attempts.append(quantity)
            if quantity > 99999:
                now = now.replace(minute=33, second=0)
                raise RuntimeError("HTTP Status: 417, Code: OPENAPI_ORDER_RISK_RULE_SHARES")
        return submit(symbol, side, quantity, kind, **kwargs)

    broker.submit_order = limited
    path = tmp_path / "ledger.json"
    loop = MonitorLoop(broker, config, now_provider=lambda: now, allow_entries=True,
                       performance_store=EquityPerformanceStore(path, "test"))
    monkeypatch.setattr(loop, "_passes_confirmation", lambda *args, **kwargs: True)
    snapshot = replace(_snapshot("PICK", 2, -6 if bearish else 6, 1 if fallback else 5,
                                 2 if bearish else 1.9, 2.1 if bearish else 2), bid=2, ask=2)
    summary = LoopSummary()
    chosen = loop._select_candidate([snapshot if fallback else _reach_ready(snapshot)], summary)
    assert chosen is not None and chosen[1] is fallback
    loop._enter(chosen, summary)
    first, = summary.entries
    assert first.side is (OrderSide.SHORT if bearish else OrderSide.BUY)
    assert attempts == [199999, 99999]

    broker.restore_tracked_order = lambda client_id, record: first
    ledger = EquityPerformanceStore(path, "test")
    loop = MonitorLoop(broker, config, now_provider=lambda: now, allow_entries=True, performance_store=ledger)
    assert _poll_interval(loop, config, 30) == 2.5
    assert not loop.run_once().entries and first.status is OrderStatus.OPEN
    # Both tiers step below each working bracket leg size.
    for second, expected in ((50, 99998), (59, 5013)):
        now = now.replace(minute=34, second=second)
        broker.process_quote(replace(quote, asof=now))
        follow, = loop.run_once().entries
        assert follow.quantity == expected and follow.side == first.side
        assert ledger.data["allocation"]["fallback"] is fallback
    assert _poll_interval(loop, config, 30) == 1
    now = now.replace(hour=15, minute=59, second=0) if fallback else now.replace(minute=35, second=0)
    assert not loop.run_once().entries and follow.status is OrderStatus.CANCELED
    assert ledger.data["allocation"] is None
    assert sum(stop.quantity for stop in loop._protection_orders("PICK")) == (0 if fallback else 2 * 199997)
    if fallback:
        assert loop.exit_plans["PICK"].liquidation_requested


@pytest.mark.parametrize("bearish", [False, True])
@pytest.mark.parametrize("paradox, blocked, expected", [
    (True, False, "LOW"), (True, True, "HIGH_WEAK"), (False, False, "HIGH"),
])
def test_price_priority_fallback_ranks_eligible_reads(monkeypatch, bearish, paradox, blocked, expected):
    import god_help_tradebot.monitor as monitor
    from god_help_tradebot.screen import RankedCandidate

    broker = PaperBroker(1_000)
    config = BotConfig(account_price_priority=True, allow_shorts=True, paradox_fallback=paradox)
    loop = MonitorLoop(broker, config, now_provider=_open_now)
    lower = _snapshot("LOW", 4, 6, 1.5, 3.9, 4.3)
    higher = _snapshot("HIGH", 300, 6, 1.5, 290, 310)
    weakest = _snapshot("HIGH_WEAK", 300, 6, 1.5, 290, 310)
    tied = _snapshot("TIED", 200, 6, 1.5, 190, 210)
    reads = [RankedCandidate(higher, 0.9), RankedCandidate(tied, 0.2),
             RankedCandidate(weakest, 0.2), RankedCandidate(lower, 0.01)]
    monkeypatch.setattr(monitor, "screen_candidates", lambda *args: [] if bearish else reads)
    monkeypatch.setattr(monitor, "screen_loser_candidates", lambda *args: reads if bearish else [])
    monkeypatch.setattr(loop, "_paradox_tape_ok", lambda symbol, direction, summary: not (blocked and symbol == "LOW"))
    selected = loop._best_odds_fallback([], monitor.LoopSummary())
    assert selected[0].candidate.snapshot.symbol == expected
    assert selected[0].profile == ("fallback_loser" if bearish else "fallback")


def test_price_priority_keeps_inverse_fallback_and_refreshes_entry_funds(tmp_path):
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    for change, expected_side in ((6, OrderSide.SHORT), (-6, OrderSide.BUY)):
        snapshot = _snapshot("HIGH", 300, change, 1.5, 290, 330)
        broker = PaperBroker(1_000)
        funds = iter([Decimal("1000"), Decimal("600")])
        broker.get_buying_power = lambda: next(funds)
        broker.last_quotes["HIGH"] = Quote("HIGH", Decimal("299.99"), Decimal("300.01"), Decimal("300"))
        ledger = EquityPerformanceStore(tmp_path / f"{expected_side.value}.json", "test-account")
        loop = MonitorLoop(broker, BotConfig(account_price_priority=True, allow_shorts=True), now_provider=_open_now,
                   performance_store=ledger)
        summary = LoopSummary()
        chosen = loop._select_candidate([snapshot], summary)
        assert chosen[1] is True
        loop._enter(chosen, summary)
        assert summary.entries[0].side is expected_side
        assert summary.entries[0].quantity == 1
        assert ledger.data["orders"][ledger.key(summary.entries[0])]["fallback"] is True


@pytest.mark.parametrize("snapshot_provider", [_bullish_fallback, _bearish_fallback])
def test_fallback_tightening_filters_weak_reads_without_changing_primary_config(tmp_path, snapshot_provider):
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    ledger = EquityPerformanceStore(tmp_path / "performance.json", "test-account")
    config = BotConfig(allow_shorts=True, min_relative_volume=2)
    loop = MonitorLoop(PaperBroker(1_000), config, now_provider=_open_now, performance_store=ledger)
    snapshot = snapshot_provider()
    assert loop._best_odds_fallback([snapshot], LoopSummary()) is not None
    ledger.data["fallback_reviews"] = [{"wins": 3}] * 5
    assert ledger.fallback_tightening_level == 4
    assert loop._best_odds_fallback([snapshot], LoopSummary()) is None
    assert loop.config == config


def test_bullish_fallback_gets_shorted() -> None:
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True),
        snapshot_provider=lambda: [_bullish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries[0].side is OrderSide.SHORT
    assert loop.exit_plans["ODDS"].direction == "short"
    assert any(e.kind == "paradox_fallback" for e in summary.events)


def test_bullish_fallback_stands_down_when_shorts_are_off() -> None:
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=False),
        snapshot_provider=lambda: [_bullish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries == []
    assert any(e.kind == "fallback_paradox_blocked" for e in summary.events)


def test_bearish_fallback_gets_bought_long() -> None:
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True),
        snapshot_provider=lambda: [_bearish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries[0].side is OrderSide.BUY
    assert loop.exit_plans["BUMR"].direction == "long"
    assert any(e.kind == "paradox_fallback" and "buying it instead" in e.detail for e in summary.events)


def test_bearish_fallback_needs_shorts_enabled() -> None:
    # Bearish reads only exist when the loser screen runs (shorts enabled);
    # with shorts off a loser was never a candidate, so there's nothing to
    # paradox — stand down.
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=False),
        snapshot_provider=lambda: [_bearish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries == []


def test_paradox_can_be_disabled_for_with_grain_fallback() -> None:
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(paradox_fallback=False, fallback_after_minutes=0),
        snapshot_provider=lambda: [_bullish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries[0].side is OrderSide.BUY  # old behavior: with the read
    assert not any(e.kind == "paradox_fallback" for e in summary.events)


# --- Safety rail 1: fallbacks wait for the tape to develop ---------------------


def test_fallback_waits_for_the_first_hour() -> None:
    broker = PaperBroker(10_000)
    state = {"now": datetime(2026, 10, 7, 9, 50, tzinfo=EASTERN)}  # 20 min in
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True),
        snapshot_provider=lambda: [_bullish_fallback()],
        now_provider=lambda: state["now"],
        allow_entries=True,
        flatten_before_close=False,
    )

    first = loop.run_once()
    assert not first.entries  # too early — nothing faded blind at the open

    state["now"] = datetime(2026, 10, 7, 10, 40, tzinfo=EASTERN)  # past the hour
    second = loop.run_once(first)
    assert second.entries and second.entries[0].side is OrderSide.SHORT


def test_fallback_window_is_tunable_to_zero() -> None:
    broker = PaperBroker(10_000)
    early = datetime(2026, 10, 7, 9, 50, tzinfo=EASTERN)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True, fallback_after_minutes=0),
        snapshot_provider=lambda: [_bullish_fallback()],
        now_provider=lambda: early,
        allow_entries=True,
        flatten_before_close=False,
    )

    assert loop.run_once().entries  # window disabled — fallback fires at 9:50


# --- Safety rail 2: never fade a read the tape is confirming --------------------


def _webull_stub_broker(trend: str, monkeypatch) -> WebullSandboxBroker:
    """A minimally-connected Webull adapter whose tape reads `trend`."""
    import god_help_tradebot.patterns as patterns

    monkeypatch.setattr(patterns, "trend_direction", lambda broker, symbol: trend)
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.session = SimpleNamespace()  # marks it connected
    broker._orders = {}
    broker.get_positions = lambda: {}
    return broker


def test_paradox_short_stands_down_on_an_up_tape(monkeypatch) -> None:
    # The bullish read isn't weak — it's RIGHT. Shorting it would be a squeeze.
    broker = _webull_stub_broker("up", monkeypatch)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True, fallback_after_minutes=0),
        snapshot_provider=lambda: [_bullish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries == []
    assert any(e.kind == "paradox_tape_blocked" for e in summary.events)


def test_paradox_long_stands_down_on_a_down_tape(monkeypatch) -> None:
    # The bearish read is confirmed by the tape — don't catch the falling knife.
    broker = _webull_stub_broker("down", monkeypatch)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True, fallback_after_minutes=0),
        snapshot_provider=lambda: [_bearish_fallback()],
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries == []
    assert any(e.kind == "paradox_tape_blocked" for e in summary.events)


# --- Weakest conviction is the paradox's juiciest target ------------------------


def _two_bullish_survivors() -> list[MarketSnapshot]:
    # Both fail the real gates (rvol < 2) but survive the relaxed fallback.
    stronger = _snapshot("WEAK1", 4.00, change_percent=6.0, relative_volume=1.5, day_low=3.90, day_high=4.20)
    weaker = _snapshot("WEAK2", 4.00, change_percent=2.0, relative_volume=1.2, day_low=3.95, day_high=4.10)
    return [stronger, weaker]


def test_paradox_fallback_targets_the_weakest_conviction() -> None:
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(allow_shorts=True, fallback_after_minutes=0),
        snapshot_provider=_two_bullish_survivors,
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    # WEAK2 carries the lower score — the read most likely to fail — so the
    # paradox shorts IT, not the stronger survivor.
    assert summary.entries[0].symbol == "WEAK2"
    assert summary.entries[0].side is OrderSide.SHORT


@pytest.mark.parametrize("permitted", ["WEAK1", "WEAK2", None])
def test_full_allocation_tries_next_eligible_fallback_or_stands_down(tmp_path, permitted):
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(10_000)
    broker.get_buying_power = lambda: broker.cash
    for snap in _two_bullish_survivors():
        # A wide valid book is eligible; crossed books still block submission.
        bid, ask = (Decimal("3.60"), Decimal("4.40")) if snap.symbol == permitted else (Decimal("4.40"), Decimal("3.60"))
        broker.last_quotes[snap.symbol] = Quote(snap.symbol, bid, ask, Decimal("4"))
    ledger = EquityPerformanceStore(tmp_path / "ledger.json", "sandbox")
    loop = MonitorLoop(
        broker, regular_session_strategy(BotConfig()), performance_store=ledger,
        snapshot_provider=_two_bullish_survivors, now_provider=_open_now, allow_entries=True,
    )
    summary = loop.run_once()
    if permitted is None:
        assert not summary.entries
        assert any(e.kind == "quote_rejected" for e in summary.events)
    else:
        order, = summary.entries
        assert (order.symbol, order.side, order.order_type) == (permitted, OrderSide.BUY, OrderType.MARKET)
        assert ledger.data["orders"][ledger.key(order)]["fallback"] is True


def test_live_and_lab_fallback_allow_wide_spread_without_a_hidden_cap(tmp_path):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore
    from god_help_tradebot.strategy_lab import rank_fallback

    config = regular_session_strategy(BotConfig())
    wide = replace(_two_bullish_survivors()[0], bid=1, ask=19)
    broker = PaperBroker(100)
    broker.last_quotes[wide.symbol] = Quote(wide.symbol, Decimal("1"), Decimal("19"), Decimal(str(wide.price)))
    loop = MonitorLoop(broker, config,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test"),
                       now_provider=_opening_minute)
    chosen = loop._loose_fallback([wide], LoopSummary())
    assert chosen is not None and chosen[0].candidate.snapshot.symbol == wide.symbol
    assert rank_fallback([wide], config)[0][1].symbol == wide.symbol
    assert not rank_fallback([wide], replace(config, spread_cap_enabled=True))


def _tied_bullish_survivors() -> list[MarketSnapshot]:
    # One read under two symbols: equally weak, so only the tiebreaks (quality rung, tape, symbol) can separate them.
    from dataclasses import replace
    read = _two_bullish_survivors()[0]
    return [replace(read, symbol="TIE1"), replace(read, symbol="TIE2")]


@pytest.mark.parametrize("rows, trends, expected", [
    (_two_bullish_survivors, {"WEAK1": "down", "WEAK2": "up"}, "WEAK2"),  # a friendlier tape never displaces the weaker read
    (_two_bullish_survivors, {"WEAK1": None, "WEAK2": None}, "WEAK2"),
    (_tied_bullish_survivors, {"TIE1": "up", "TIE2": "down"}, "TIE2"),  # equally weak: the tape that agrees with the short decides
    (_tied_bullish_survivors, {"TIE1": "up", "TIE2": "up"}, "TIE1"),  # every tape disagrees: symbol order
    (_tied_bullish_survivors, {"TIE1": None, "TIE2": None}, "TIE1"),  # no tape data at all
])
def test_loose_fallback_uses_the_tape_only_as_a_tiebreak(tmp_path, monkeypatch, rows, trends, expected):
    import god_help_tradebot.patterns as patterns
    from peak_scenarios import legacy_peak_config as regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    monkeypatch.setattr(patterns, "trend_direction", lambda broker, symbol: trends[symbol])
    broker = WebullSandboxBroker.__new__(WebullSandboxBroker)
    broker.session = SimpleNamespace()
    broker._orders = {}
    broker.get_positions = lambda: {}
    broker.get_execution_quote = lambda symbol: Quote(symbol, *map(Decimal, ("3.99", "4.01", "4", "100", "50")))
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_opening_minute,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "sandbox"))

    chosen, is_fallback = loop._loose_fallback(rows(), LoopSummary())

    assert is_fallback and chosen.profile == "fallback"
    assert chosen.candidate.snapshot.symbol == expected


def test_fallback_keeps_searching_after_a_page_of_missing_quotes(tmp_path):
    from dataclasses import replace
    from peak_scenarios import legacy_peak_config as regular_session_strategy
    from god_help_tradebot.monitor import FALLBACK_EXAMINE_LIMIT, LoopSummary
    from god_help_tradebot.state import EquityPerformanceStore

    rows = [replace(_two_bullish_survivors()[0], symbol=f"T{i:02d}") for i in range(FALLBACK_EXAMINE_LIMIT + 1)]
    broker = PaperBroker(10_000)
    last = rows[-1].symbol
    broker.last_quotes[last] = Quote(last, *map(Decimal, ("4", "4", "4")))
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_opening_minute,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "sandbox"))
    assert loop._loose_fallback(rows, LoopSummary()) is None
    chosen, _ = loop._loose_fallback(rows, LoopSummary())
    assert chosen.candidate.snapshot.symbol == last


def _tightened_fallback_loop(tmp_path, monkeypatch, level, quotes, rows=_two_bullish_survivors):
    from peak_scenarios import legacy_peak_config as regular_session_strategy
    from god_help_tradebot.state import EquityPerformanceStore

    monkeypatch.setattr(EquityPerformanceStore, "fallback_tightening_level", property(lambda self: level))
    broker = PaperBroker(10_000)
    broker.get_buying_power = lambda: broker.cash
    for symbol, (bid, ask) in quotes.items():
        broker.last_quotes[symbol] = Quote(symbol, Decimal(bid), Decimal(ask), Decimal("4"))
    return MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_opening_minute, allow_entries=True,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "sandbox"),
                       snapshot_provider=rows)


@pytest.mark.parametrize("rows, level, expected", [
    (_two_bullish_survivors, 0, "WEAK2"),
    (_two_bullish_survivors, 4, "WEAK2"),  # WEAK1 clears all four rungs, WEAK2 only two: the weaker read still wins
    (_tied_bullish_survivors, 0, "TIE1"),  # equally weak, no learned preference: symbol order
    (_tied_bullish_survivors, 1, "TIE1"),  # both clear rung 1
    (_tied_bullish_survivors, 4, "TIE2"),  # TIE2's tight book clears rung 4; TIE1's 4% spread only rung 1
])
def test_learned_fallback_tightening_only_breaks_ties_between_equally_weak_reads(tmp_path, monkeypatch, rows, level, expected):
    loop = _tightened_fallback_loop(tmp_path, monkeypatch, level,
                                    {"WEAK1": ("3.99", "4.01"), "WEAK2": ("3.99", "4.01"),
                                     "TIE1": ("3.92", "4.08"), "TIE2": ("3.99", "4.01")}, rows)
    summary = loop.run_once()
    order, = summary.entries
    assert (order.symbol, order.side, order.order_type) == (expected, OrderSide.SHORT, OrderType.LIMIT)
    assert not any(e.kind == "protective_bracket_submitted" for e in summary.events)


def test_learned_fallback_tightening_never_vetoes_a_base_eligible_pick(tmp_path, monkeypatch):
    # At full tightening (rung 4 wants >=150k volume and a <=2% spread) WEAK2's 120k volume and
    # 4% spread clear only rung 1, which still qualifies: a learned preference must not cost the trade.
    loop = _tightened_fallback_loop(tmp_path, monkeypatch, 4, {"WEAK2": ("3.92", "4.08")})
    summary = loop.run_once()
    order, = summary.entries
    assert order.symbol == "WEAK2"
    assert any(e.kind == "fallback_entry_candidate" and "rung 1/4" in e.detail for e in summary.events)


def test_fallback_examines_several_pages_in_one_poll_for_an_early_entry(tmp_path):
    from dataclasses import replace
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import FALLBACK_EXAMINE_LIMIT
    from god_help_tradebot.state import EquityPerformanceStore

    rows = [replace(_two_bullish_survivors()[0], symbol=f"T{i:02d}") for i in range(2 * FALLBACK_EXAMINE_LIMIT + 1)]
    broker = PaperBroker(10_000)
    broker.get_buying_power = lambda: broker.cash
    last = rows[-1].symbol
    broker.last_quotes[last] = Quote(last, *map(Decimal, ("3.99", "4.01", "4")))
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=_open_now, allow_entries=True,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "sandbox"),
                       snapshot_provider=lambda: rows)
    order, = loop.run_once().entries
    assert order.symbol == last


def test_with_grain_fallback_keeps_the_strongest_conviction() -> None:
    broker = PaperBroker(10_000)
    loop = MonitorLoop(
        broker,
        BotConfig(paradox_fallback=False, fallback_after_minutes=0),
        snapshot_provider=_two_bullish_survivors,
        now_provider=_open_now,
        allow_entries=True,
        flatten_before_close=False,
    )

    summary = loop.run_once()

    assert summary.entries[0].symbol == "WEAK1"
    assert summary.entries[0].side is OrderSide.BUY

@pytest.mark.parametrize("weak_sign, expected", [(1, OrderSide.SHORT), (-1, OrderSide.BUY)])
def test_weakest_across_both_directions_survives_roster_change(tmp_path, monkeypatch, weak_sign, expected):
    from dataclasses import replace
    from god_help_tradebot.monitor import FALLBACK_EXAMINE_LIMIT, LoopSummary

    rows = [_snapshot("BULL", 4, 6, 2, 3.9, 4.1), _snapshot("BEAR", 4, -6, 2, 3.9, 4.1),
            _snapshot("WEAK", 4, weak_sign, 0.6, 3.9, 4.1),
            _snapshot("RIVAL", 4, -2 * weak_sign, 1.3, 3.9, 4.1)]
    loop = _tightened_fallback_loop(tmp_path, monkeypatch, 4,
                                    {s.symbol: ("3.99", "4.01") for s in rows}, lambda: rows)
    old = [replace(rows[0], symbol=f"OLD{i}") for i in range(FALLBACK_EXAMINE_LIMIT + 1)]
    assert loop._loose_fallback(old, LoopSummary()) is None
    assert loop._fallback_quote_offset == FALLBACK_EXAMINE_LIMIT
    rows.extend(old)
    summary = LoopSummary()
    chosen = loop._loose_fallback(rows, summary)
    assert chosen and chosen[1]
    loop._enter(chosen, summary)
    order, = summary.entries
    assert (order.symbol, order.side) == ("WEAK", expected)
