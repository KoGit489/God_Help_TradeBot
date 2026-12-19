from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING, ROUND_DOWN, ROUND_FLOOR

from .config import BotConfig
from .paper import OrderType

# Keep headroom for market fills. The platform can impose a lower per-order
# share limit than the general ceiling, even for a previously accepted size.
MARKET_ORDER_HEADROOM = Decimal("0.98")
MAX_ORDER_QUANTITY = 199_999
OPENING_CHUNK_LIMIT = MAX_ORDER_QUANTITY
MAX_SHARE_REDUCTIONS = 6  # 199,999 down to 3,124 even under the 4,999-share stress
MIN_TICK = Decimal("0.0001")


def buffered_limit_price(touch: Decimal, *, buy: bool, buffer_percent: float) -> Decimal:
    """Round toward execution; a sub-tick sell limit can round to zero and cannot be placed."""
    buffer = Decimal(str(buffer_percent)) / 100
    price = touch * (1 + buffer if buy else 1 - buffer)
    tick = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return price.quantize(tick, rounding=ROUND_CEILING if buy else ROUND_FLOOR)


# Exits are limit orders priced through the far side of the book. A limit never fills worse than its
# price and a marketable one still fills at the resting bids/asks, so the collar costs nothing in a
# liquid book and only bounds the damage in a thin one. Each unfilled re-price doubles the collar.
EXIT_COLLAR_PERCENT = 1.0
FORCED_EXIT_COLLAR_PERCENT = 2.0
MAX_EXIT_COLLAR_PERCENT = 8.0
MAX_EXIT_ATTEMPTS = 6


def exit_collar_percent(*, forced: bool = False, attempt: int = 0) -> float:
    """Distance past the touch for an exit limit: doubles per attempt up to the cap."""
    base = FORCED_EXIT_COLLAR_PERCENT if forced else EXIT_COLLAR_PERCENT
    return min(MAX_EXIT_COLLAR_PERCENT, base * 2 ** min(max(int(attempt), 0), MAX_EXIT_ATTEMPTS))


def exit_limit_price(bid: Decimal | None, ask: Decimal | None, last: Decimal | None, *, sell: bool,
                     forced: bool = False, attempt: int = 0) -> Decimal:
    """Marketable limit that crosses the book at once.

    A sell is priced below the lower of bid and last trade, a cover above the higher of ask and
    last trade, so a quote that lags the tape cannot leave the order resting. Raises ValueError when
    no usable price exists.
    """
    side_touch = bid if sell else ask
    candidates = [value for value in (side_touch, last)
                  if value is not None and value.is_finite() and value > 0]
    if not candidates:
        raise ValueError("exit limit requires a positive bid/ask or last price")
    touch = min(candidates) if sell else max(candidates)
    collar = Decimal(str(exit_collar_percent(forced=forced, attempt=attempt))) / 100
    price = touch * (1 - collar if sell else 1 + collar)
    # Penny prices are valid on both sides of $1, so a market at or above $1 keeps the penny grid even when
    # a sell crosses below it; sub-dollar markets use four decimals.
    tick = Decimal("0.01") if touch >= 1 or price >= 1 else MIN_TICK
    price = price.quantize(tick, rounding=ROUND_FLOOR if sell else ROUND_CEILING)
    # A sub-tick sell would round to zero; the lowest placeable price still crosses every bid.
    return max(price, MIN_TICK)


def affordable_buy_limit(ask: Decimal, *, buffer_percent: float, buying_power: Decimal) -> Decimal | None:
    """Keep as much of the crossing buffer as one whole share's funding allows."""
    if buying_power < ask:
        return None
    limit = buffered_limit_price(ask, buy=True, buffer_percent=buffer_percent)
    if limit <= buying_power:
        return limit
    tick = Decimal("0.01") if buying_power >= 1 else Decimal("0.0001")
    funded = buying_power.quantize(tick, rounding=ROUND_FLOOR)
    return funded if funded >= ask else None


def depth_chunk(requested: int, displayed: Decimal | None) -> int:
    """Size a single entry at the opposing touch. Leave the campaign budget unchanged."""
    if displayed is None:
        return requested  # Legacy simulators without a displayed book.
    if not displayed.is_finite() or displayed < 1:
        return 0
    return int(min(requested, displayed))


def allocation_quantity(buying_power: Decimal, price: Decimal, remaining_budget: Decimal,
                        order_type: OrderType = OrderType.MARKET) -> int:
    if any(not value.is_finite() for value in (buying_power, price, remaining_budget)) or price <= 0:
        raise ValueError("allocation requires finite buying power, budget and a positive price")
    headroom = MARKET_ORDER_HEADROOM if order_type is OrderType.MARKET else Decimal("1")
    budget = max(Decimal("0"), min(remaining_budget, buying_power * headroom))
    return min(MAX_ORDER_QUANTITY, int(budget / price))


@dataclass(frozen=True)
class TradePlan:
    entry_price: Decimal
    stop_price: Decimal
    target_price: Decimal
    quantity: int
    risk_usd: Decimal


def build_trade_plan(
    entry_price: float,
    stop_price: float,
    config: BotConfig,
    account_value: float | None = None,
    order_type: OrderType = OrderType.MARKET,
) -> TradePlan:
    entry = Decimal(str(entry_price))
    stop = Decimal(str(stop_price))
    headroom = MARKET_ORDER_HEADROOM if order_type is OrderType.MARKET else Decimal("1")
    if not config.accepts_price(float(entry)) or not stop.is_finite() or stop <= 0:
        raise ValueError("entry must meet the minimum price and price limit; prices must be positive")
    if stop >= entry:
        raise ValueError("stop_price must be below entry_price for a long trade")
    if not config.account_price_priority and entry > Decimal(str(config.max_symbol_price)):
        raise ValueError("entry price exceeds the configured symbol price limit")

    if (config.account_price_priority or config.full_account_allocation) and (account_value is None or not Decimal(str(account_value)).is_finite() or account_value <= 0):
        raise ValueError("current buying power is required for account price priority")
    if config.account_price_priority or config.full_account_allocation or (config.position_pct_of_account > 0 and account_value is not None):
        # Account-percentage mode: deploy that fraction of the account; the stop
        # distance defines the dollar risk, and the bracket caps the downside.
        max_value = (
            Decimal(str(account_value))
            * Decimal("1" if config.account_price_priority or config.full_account_allocation else str(config.position_pct_of_account))
            * headroom
        )
        quantity = int((max_value / entry).to_integral_value(rounding=ROUND_DOWN))
    else:
        risk_per_share = entry - stop
        configured_risk = Decimal(str(config.risk_per_trade_usd))
        quantity_by_risk = int((configured_risk / risk_per_share).to_integral_value(rounding=ROUND_DOWN))
        max_value = Decimal(str(config.max_position_value_usd))
        quantity_by_value = int((max_value / entry).to_integral_value(rounding=ROUND_DOWN))
        quantity = min(quantity_by_risk, quantity_by_value)
    if config.daily_peak_mode:
        if account_value is None or not Decimal(str(account_value)).is_finite() or account_value <= 0:
            raise ValueError("daily peak sizing requires current buying power")
        quantity = min(quantity, int(Decimal(str(account_value)) * headroom / entry))
    quantity = min(quantity, MAX_ORDER_QUANTITY)
    if quantity < 1:
        raise ValueError("configured limits do not allow one share at this stop distance")

    risk_per_share = entry - stop
    target = entry + (risk_per_share * Decimal(str(config.reward_multiple)))
    actual_risk = (risk_per_share * quantity).quantize(Decimal("0.01"))
    return TradePlan(entry, stop, target, quantity, actual_risk)


def build_short_plan(
    entry_price: float,
    stop_price: float,
    config: BotConfig,
    account_value: float | None = None,
    order_type: OrderType = OrderType.MARKET,
) -> TradePlan:
    """Short-side plan: stop sits ABOVE entry, target BELOW. Flipped long math."""
    entry = Decimal(str(entry_price))
    stop = Decimal(str(stop_price))
    headroom = MARKET_ORDER_HEADROOM if order_type is OrderType.MARKET else Decimal("1")
    if not config.accepts_price(float(entry)) or not stop.is_finite() or stop <= 0:
        raise ValueError("entry must meet the minimum price and price limit; prices must be positive")
    if stop <= entry:
        raise ValueError("stop_price must be above entry_price for a short trade")
    if not config.account_price_priority and entry > Decimal(str(config.max_symbol_price)):
        raise ValueError("entry price exceeds the configured symbol price limit")

    if (config.account_price_priority or config.full_account_allocation) and (account_value is None or not Decimal(str(account_value)).is_finite() or account_value <= 0):
        raise ValueError("current buying power is required for account price priority")
    if config.account_price_priority or config.full_account_allocation or (config.position_pct_of_account > 0 and account_value is not None):
        max_value = (
            Decimal(str(account_value))
            * Decimal("1" if config.account_price_priority or config.full_account_allocation else str(config.position_pct_of_account))
            * headroom
        )
        quantity = int((max_value / entry).to_integral_value(rounding=ROUND_DOWN))
    else:
        risk_per_share = stop - entry
        configured_risk = Decimal(str(config.risk_per_trade_usd))
        quantity_by_risk = int((configured_risk / risk_per_share).to_integral_value(rounding=ROUND_DOWN))
        max_value = Decimal(str(config.max_position_value_usd))
        quantity_by_value = int((max_value / entry).to_integral_value(rounding=ROUND_DOWN))
        quantity = min(quantity_by_risk, quantity_by_value)
    if config.daily_peak_mode:
        if account_value is None or not Decimal(str(account_value)).is_finite() or account_value <= 0:
            raise ValueError("daily peak sizing requires current buying power")
        quantity = min(quantity, int(Decimal(str(account_value)) * headroom / entry))
    quantity = min(quantity, MAX_ORDER_QUANTITY)
    if quantity < 1:
        raise ValueError("configured limits do not allow one share at this stop distance")

    risk_per_share = stop - entry
    target = entry - (risk_per_share * Decimal(str(config.reward_multiple)))
    if target <= 0:
        raise ValueError("reward multiple pushes the short target below zero")
    actual_risk = (risk_per_share * quantity).quantize(Decimal("0.01"))
    return TradePlan(entry, stop, target, quantity, actual_risk)