from decimal import Decimal

import pytest

from god_help_tradebot import BotConfig, build_trade_plan
from god_help_tradebot.risk import exit_collar_percent, exit_limit_price


def test_trade_plan_respects_risk_and_position_caps() -> None:
    plan = build_trade_plan(2.00, 1.90, BotConfig(risk_per_trade_usd=25, max_position_value_usd=100))

    assert plan.quantity == 50
    assert plan.target_price == Decimal("2.30")
    assert plan.risk_usd == Decimal("5.00")


def test_trade_plan_rejects_invalid_stop() -> None:
    with pytest.raises(ValueError, match="stop_price"):
        build_trade_plan(2.00, 2.10, BotConfig())


def test_trade_plan_rejects_price_above_limit() -> None:
    with pytest.raises(ValueError, match="price limit"):
        build_trade_plan(20.01, 19.90, BotConfig())


@pytest.mark.parametrize("forced, attempts, expected", [
    (False, (0, 1, 2, 3, 4, 9), (1.0, 2.0, 4.0, 8.0, 8.0, 8.0)),
    (True, (0, 1, 2, 3, 9), (2.0, 4.0, 8.0, 8.0, 8.0)),
])
def test_exit_collar_doubles_per_attempt_up_to_the_cap(forced, attempts, expected) -> None:
    assert tuple(exit_collar_percent(forced=forced, attempt=attempt) for attempt in attempts) == expected
    assert exit_collar_percent(attempt=-3) == 1.0  # a bad counter never widens the first price


@pytest.mark.parametrize("bid, ask, last, sell, forced, attempt, expected", [
    # A sell goes below the touch; a cover goes above it, rounded toward execution.
    ("10.00", "10.02", "10.01", True, False, 0, "9.90"),
    ("10.00", "10.02", "10.01", False, False, 0, "10.13"),
    ("10.00", "10.02", "10.01", True, True, 2, "9.20"),
    # A quote that lags the tape cannot leave the order resting: the lower of bid/last (sell) or the higher of ask/last (cover) wins.
    ("15.20", "15.21", "15.28", False, False, 0, "15.44"),
    ("15.20", "15.21", "15.28", False, True, 0, "15.59"),
    ("15.20", "15.21", "15.10", True, True, 0, "14.79"),
    # Sub-dollar prices use four decimals; crossing below $1 from above keeps the penny grid.
    ("0.50", "0.51", "0.505", True, False, 0, "0.4950"),
    ("0.50", "0.51", "0.505", False, False, 0, "0.5151"),
    ("1.00", "1.01", "1.00", True, False, 0, "0.99"),
])
def test_exit_limit_price_crosses_the_book_and_rounds_toward_execution(bid, ask, last, sell, forced, attempt, expected) -> None:
    price = exit_limit_price(Decimal(bid), Decimal(ask), Decimal(last), sell=sell, forced=forced, attempt=attempt)
    assert price == Decimal(expected)


def test_exit_limit_price_uses_whichever_price_is_valid_and_refuses_when_none_is() -> None:
    assert exit_limit_price(None, Decimal("5.00"), Decimal("5.00"), sell=True) == Decimal("4.95")
    assert exit_limit_price(Decimal("0"), None, Decimal("7.00"), sell=False) == Decimal("7.07")
    assert exit_limit_price(Decimal("NaN"), Decimal("Infinity"), Decimal("3.00"), sell=True) == Decimal("2.97")
    for bid, ask, last in ((None, None, None), (Decimal("0"), Decimal("0"), None), (Decimal("-1"), Decimal("-1"), Decimal("NaN"))):
        with pytest.raises(ValueError):
            exit_limit_price(bid, ask, last, sell=True)
        with pytest.raises(ValueError):
            exit_limit_price(bid, ask, last, sell=False)


def test_exit_limit_price_never_rounds_a_sub_tick_sell_to_zero() -> None:
    price = exit_limit_price(Decimal("0.0001"), Decimal("0.0002"), Decimal("0.0001"), sell=True, forced=True, attempt=3)
    assert price == Decimal("0.0001")
