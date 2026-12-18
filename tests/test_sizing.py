from decimal import Decimal

import pytest

from god_help_tradebot import BotConfig, build_trade_plan
from god_help_tradebot.risk import build_short_plan


@pytest.mark.parametrize("build,stop", [(build_trade_plan, 270.0), (build_short_plan, 330.0)])
def test_account_price_priority_uses_buying_power_above_legacy_price_cap(build, stop):
    config = BotConfig(account_price_priority=True)
    plan = build(300.0, stop, config, account_value=100_000)
    assert plan.quantity == 326
    assert plan.entry_price * plan.quantity <= Decimal("98000")
    assert build(300.0, stop, config, account_value=1_000).quantity == 3


@pytest.mark.parametrize("buying_power", [None, 0, -1, float("nan"), float("inf")])
def test_account_price_priority_never_falls_back_to_fixed_caps(buying_power):
    for build, stop in ((build_trade_plan, 270.0), (build_short_plan, 330.0)):
        with pytest.raises(ValueError, match="buying power"):
            build(300.0, stop, BotConfig(account_price_priority=True), account_value=buying_power)


def test_account_price_priority_preserves_share_cap_and_allows_sub_dollar_prices():
    plan = build_trade_plan(0.50, 0.45, BotConfig(account_price_priority=True), account_value=1_000_000)
    assert plan.quantity == 199_999


@pytest.mark.parametrize("build,stop_ratio", [(build_trade_plan, 0.9), (build_short_plan, 1.1)])
def test_regular_strategy_pins_inclusive_band_and_keeps_market_headroom(build, stop_ratio):
    from god_help_tradebot.config import regular_session_strategy

    config = regular_session_strategy(BotConfig(min_symbol_price=2, max_symbol_price=5, account_price_priority=True))
    for price in (1, 20):
        assert build(price, price * stop_ratio, config, account_value=1000).quantity == 980 // price
        with pytest.raises(ValueError, match="one share"):
            build(price, price * stop_ratio, config, account_value=price)
    for price in (0.99, 20.01):
        with pytest.raises(ValueError, match="price limit"):
            build(price, price * stop_ratio, config, account_value=1000)


@pytest.mark.parametrize("buying_power", [None, Decimal("0"), Decimal("-1"), Decimal("NaN")])
def test_entry_scan_is_blocked_without_spendable_buying_power(monkeypatch, buying_power):
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.monitor import LoopSummary

    broker = PaperBroker(1_000)
    broker.get_buying_power = lambda: buying_power
    loop = MonitorLoop(broker, BotConfig(account_price_priority=True))
    monkeypatch.setattr(loop, "_market_open", lambda: True)
    monkeypatch.setattr(loop, "_in_entry_cooldown", lambda: False)
    monkeypatch.setattr(loop, "_gather_snapshots", lambda *args: pytest.fail("must not scan without buying power"))
    summary = LoopSummary()
    loop._maybe_enter(summary)
    assert summary.events[-1].kind == "sizing_blocked"


def test_buying_power_is_refreshed_before_each_candidate_scan(monkeypatch):
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.monitor import LoopSummary

    broker = PaperBroker(1_000)
    funds = iter([Decimal("1000000"), Decimal("500")])
    broker.get_buying_power = lambda: next(funds)
    loop = MonitorLoop(broker, BotConfig(account_price_priority=True))
    monkeypatch.setattr(loop, "_market_open", lambda: True)
    monkeypatch.setattr(loop, "_in_entry_cooldown", lambda: False)
    budgets = []
    monkeypatch.setattr(loop, "_gather_snapshots", lambda power: budgets.append(power) or [])
    summary = LoopSummary()
    loop._maybe_enter(summary)
    loop._maybe_enter(summary)
    assert "$1,000,000.00" in summary.events[0].detail
    assert "$500.00" in summary.events[1].detail
    assert budgets == [1000000, 500]


@pytest.mark.parametrize("bid,ask,last,allowed", [
    ("9.75", "10.25", "9.75", True), ("9.74", "10.26", "10", True),
    ("1", "19", "10", True), ("11", "9", "10", False), ("NaN", "10", "10", False),
    ("19.99", "20.01", "20", False), ("0.99", "1.01", "1", False),
    ("19.98", "20", "20.01", False),
])
@pytest.mark.parametrize("fallback", [False, True])
def test_uncapped_submission_still_enforces_live_price_band_and_valid_book(tmp_path, bid, ask, last, allowed, fallback):
    from datetime import datetime
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.config import regular_session_strategy
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.paper import OrderSide, OrderType, Quote
    from god_help_tradebot.schedule import EASTERN
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(100)
    broker.get_buying_power = lambda: broker.cash
    now = datetime(2026, 12, 11, 11 if fallback else 9, 30, tzinfo=EASTERN)
    loop = MonitorLoop(broker, regular_session_strategy(BotConfig()), now_provider=lambda: now,
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "test"))
    broker.last_quotes["TEST"] = Quote("TEST", Decimal(bid), Decimal(ask), Decimal(last))
    summary = LoopSummary()
    if allowed:
        assert loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET, summary,
                                            trading_session="CORE", entry=True, fallback=fallback).quantity == 1
    else:
        with pytest.raises(ValueError, match="quote"):
            loop._submit_execution_order("TEST", OrderSide.BUY, 1, OrderType.MARKET, summary,
                                         trading_session="CORE", entry=True, fallback=fallback)
        assert not broker.orders


def test_pct_mode_deploys_fraction_of_account() -> None:
    config = BotConfig(position_pct_of_account=1.0)
    plan = build_trade_plan(2.0, 1.8, config, account_value=100_000)

    # Full account at $2.00 with the 2% market-order headroom = 49,000 shares.
    assert plan.quantity == 49_000
    assert plan.risk_usd == Decimal("9800.00")


def test_short_limit_discount_cannot_make_an_unaffordable_share_eligible(tmp_path):
    from datetime import datetime
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.paper import OrderSide, OrderType, Quote
    from god_help_tradebot.schedule import EASTERN
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(100)
    power = [Decimal("99.60")]
    broker.get_buying_power = lambda: power[0]
    broker.last_quotes["TEST"] = Quote("TEST", Decimal("99.98"), Decimal("100"), Decimal("100"))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, full_account_allocation=True, allow_shorts=True),
                       now_provider=lambda: datetime(2026, 12, 3, 10, tzinfo=EASTERN),
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "sandbox"))
    def submit():
        return loop._submit_execution_order("TEST", OrderSide.SHORT, 1, OrderType.LIMIT, LoopSummary(),
                                            trading_session="CORE", limit_price=99.48, entry=True)

    with pytest.raises(ValueError, match="cannot fund another whole share"):
        submit()
    assert not broker.orders
    power[0] = Decimal("100")
    assert submit().quantity == 1


def test_pct_mode_half_account() -> None:
    config = BotConfig(position_pct_of_account=0.5)
    plan = build_trade_plan(2.0, 1.8, config, account_value=100_000)

    assert plan.quantity == 24_500


@pytest.mark.parametrize("price,power,expected", [("100", "100.297", "100.29"), ("0.21", "0.21067", "0.2106")])
def test_buy_limit_keeps_the_affordable_part_of_its_buffer(price, power, expected, tmp_path):
    from datetime import datetime
    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.monitor import LoopSummary
    from god_help_tradebot.paper import OrderSide, OrderType, Quote
    from god_help_tradebot.schedule import EASTERN
    from god_help_tradebot.state import EquityPerformanceStore

    broker = PaperBroker(1000)
    broker.get_buying_power = lambda: Decimal(power)
    broker.last_quotes["TEST"] = Quote("TEST", Decimal(price), Decimal(price), Decimal(price))
    loop = MonitorLoop(broker, BotConfig(daily_peak_mode=True, full_account_allocation=True),
                       now_provider=lambda: datetime(2026, 12, 7, 10, tzinfo=EASTERN),
                       performance_store=EquityPerformanceStore(tmp_path / "ledger.json", "sandbox"))
    entry = loop._submit_execution_order("TEST", OrderSide.BUY, 2, OrderType.LIMIT, LoopSummary(),
                                         entry=True, trading_session="CORE")
    assert (entry.quantity, entry.limit_price) == (1, Decimal(expected))


def test_pct_mode_caps_order_quantity_below_platform_limit() -> None:
    config = BotConfig(position_pct_of_account=1.0)
    plan = build_trade_plan(1.0, 0.9, config, account_value=1_000_000)

    assert plan.quantity == 199_999


def test_fixed_mode_ignores_account_value() -> None:
    config = BotConfig()  # position_pct_of_account defaults to 0
    plan = build_trade_plan(2.0, 1.8, config, account_value=1_000_000)

    # Fixed caps rule: risk $25 / $0.20 = 125 shares, value cap 500/2 = 250 -> 125.
    assert plan.quantity == 125


def test_pct_mode_without_account_value_falls_back_to_fixed() -> None:
    config = BotConfig(position_pct_of_account=1.0)
    plan = build_trade_plan(2.0, 1.8, config, account_value=None)

    assert plan.quantity == 125


def test_pct_mode_rejects_out_of_range() -> None:
    try:
        BotConfig(position_pct_of_account=1.5)
        raise AssertionError("should reject pct > 1")
    except ValueError:
        pass


def test_pct_mode_still_enforces_symbol_price_limit() -> None:
    config = BotConfig(position_pct_of_account=1.0, max_symbol_price=5.0)
    try:
        build_trade_plan(20.0, 18.0, config, account_value=1_000_000)
        raise AssertionError("should enforce max_symbol_price")
    except ValueError:
        pass


def test_long_and_short_trade_plans_enforce_minimum_symbol_price() -> None:
    from god_help_tradebot.risk import build_short_plan

    config = BotConfig(allow_shorts=True)
    for build, entry, stop in ((build_trade_plan, 0.99, 0.90), (build_short_plan, 0.99, 1.10)):
        try:
            build(entry, stop, config)
            raise AssertionError("should enforce minimum symbol price")
        except ValueError as exc:
            assert "minimum" in str(exc)
