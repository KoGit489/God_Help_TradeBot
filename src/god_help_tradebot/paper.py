from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Callable, Iterable


class OrderSide(str, Enum):
    BUY = "BUY"
    SELL = "SELL"
    SHORT = "SHORT"


class OrderType(str, Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"


class OrderStatus(str, Enum):
    OPEN = "OPEN"
    FILLED = "FILLED"
    CANCELED = "CANCELED"


WEBULL_DEPTH_BASIS = "webull_depth_midpoint_not_trade_price"


@dataclass(frozen=True)
class Quote:
    symbol: str
    bid: Decimal
    ask: Decimal
    last: Decimal
    bid_volume: Decimal | None = None
    ask_volume: Decimal | None = None
    overnight_price: Decimal | None = None
    overnight_change_ratio: Decimal | None = None
    overnight_volume: Decimal | None = None
    extended_price: Decimal | None = None
    extended_change_ratio: Decimal | None = None
    extended_volume: Decimal | None = None
    asof: datetime | None = None
    reference_price_basis: str = "observed_trade"


@dataclass
class PaperOrder:
    order_id: int
    symbol: str
    side: OrderSide
    quantity: int
    order_type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    status: OrderStatus = OrderStatus.OPEN
    fill_price: Decimal | None = None
    client_order_id: str | None = None
    filled_quantity: int = 0
    trading_session: str = "CORE"
    time_in_force: str = "DAY"
    broker_status: str | None = None
    stop_triggered: bool = False
    pending_stop_price: Decimal | None = None
    # Position bracket legs: both legs of one take-profit/stop-loss pair share a combo id.
    combo_id: str | None = None
    leg: str | None = None


TAKE_PROFIT_LEG = "take_profit"
STOP_LOSS_LEG = "stop_loss"


def reserved_covers(orders: Iterable[PaperOrder], symbol: str) -> int:
    """Shares already claimed by working buys. The two legs of each OCO share one reservation."""
    groups: dict[str, int] = {}
    singles = 0
    for order in orders:
        if order.symbol != symbol or order.side is not OrderSide.BUY or order.status is not OrderStatus.OPEN:
            continue
        remaining = order.quantity - order.filled_quantity
        if order.combo_id:
            groups[order.combo_id] = max(groups.get(order.combo_id, 0), remaining)
        else:
            singles += remaining
    return singles + sum(groups.values())


@dataclass
class Position:
    quantity: int = 0
    average_price: Decimal = Decimal("0")


class PaperBroker:
    """Deterministic virtual broker for strategy tests; never sends live orders."""

    def __init__(self, starting_cash: float) -> None:
        self.cash = Decimal(str(starting_cash))
        if not self.cash.is_finite() or self.cash < 0:
            raise ValueError("starting_cash cannot be negative")
        self.realized_pnl = Decimal("0")
        self.positions: dict[str, Position] = {}
        self.orders: dict[int, PaperOrder] = {}
        self._paper_covers: set[int] = set()
        self.last_quotes: dict[str, Quote] = {}
        # Symbols eligible for Webull's 20:00-04:00 overnight session (none by default).
        self.overnight_symbols: set[str] = set()
        self._next_order_id = 1

    def overnight_supported(self, symbols: list[str]) -> dict[str, bool]:
        return {symbol.upper(): symbol.upper() in self.overnight_symbols for symbol in symbols}

    def submit_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: OrderType,
        *,
        limit_price: float | None = None,
        stop_price: float | None = None,
        trading_session: str = "CORE",
        time_in_force: str = "DAY",
        client_order_id: str | None = None,
    ) -> PaperOrder:
        symbol = symbol.strip().upper()
        if not symbol:
            raise ValueError("symbol is required")
        if type(quantity) is not int or quantity < 1:
            raise ValueError("quantity must be positive whole shares")
        if order_type is OrderType.LIMIT and limit_price is None:
            raise ValueError("limit_price is required for limit orders")
        if order_type is OrderType.STOP and stop_price is None:
            raise ValueError("stop_price is required for stop orders")

        order = PaperOrder(
            order_id=self._next_order_id,
            symbol=symbol.upper(),
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=self._decimal_or_none(limit_price),
            stop_price=self._decimal_or_none(stop_price),
            trading_session=trading_session,
            time_in_force=time_in_force,
            client_order_id=client_order_id,
            broker_status="SUBMITTED",
        )
        if any(price is not None and (not price.is_finite() or price <= 0)
               for price in (order.limit_price, order.stop_price)):
            raise ValueError("paper order prices must be finite and positive")
        position = self.positions.get(order.symbol)
        if side is OrderSide.BUY and position is not None and position.quantity < 0:
            # Preserve cover intent even if another exit closes the short first.
            self._paper_covers.add(order.order_id)
        self.orders[order.order_id] = order
        self._next_order_id += 1
        return order

    def submit_long_bracket(
        self,
        symbol: str,
        quantity: int,
        stop_price: float,
        target_price: float,
    ) -> tuple[PaperOrder, PaperOrder]:
        target, stop = self.submit_position_bracket(
            symbol, OrderSide.SELL, quantity, take_profit=Decimal(str(target_price)), stop_loss=Decimal(str(stop_price))
        )
        return stop, target

    def submit_position_bracket(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        *,
        take_profit: Decimal,
        stop_loss: Decimal,
        take_profit_id: str | None = None,
        stop_loss_id: str | None = None,
        combo_id: str | None = None,
    ) -> tuple[PaperOrder, PaperOrder]:
        """A GTC take-profit LIMIT and stop-loss STOP closing `quantity` of an existing position (one cancels the other)."""
        self._check_position_bracket(symbol, side, quantity, take_profit, stop_loss)
        return self._bracket_legs(symbol, side, quantity, take_profit, stop_loss, take_profit_id, stop_loss_id, combo_id)

    def _check_position_bracket(self, symbol: str, side: OrderSide, quantity: int,
                                take_profit: Decimal, stop_loss: Decimal) -> None:
        position = self.get_position(symbol)
        if position is None or position.quantity == 0 or side is not (OrderSide.SELL if position.quantity > 0 else OrderSide.BUY):
            raise RuntimeError("OPENAPI_CANT_PLACE_PSLP_WITHOUT_POSITION")
        if type(quantity) is not int or quantity < 1 or quantity > abs(position.quantity):
            raise ValueError("a position bracket cannot close more than the position")
        if side is OrderSide.BUY and quantity + reserved_covers(self.orders.values(), symbol.upper()) > -position.quantity:
            raise ValueError("a cover pair cannot exceed the unreserved short position")
        if not (take_profit.is_finite() and stop_loss.is_finite() and take_profit > 0 and stop_loss > 0):
            raise ValueError("bracket prices must be finite and positive")
        if (take_profit <= stop_loss) if side is OrderSide.SELL else (take_profit >= stop_loss):
            raise ValueError("a take-profit must sit on the profitable side of its stop-loss")

    def _bracket_legs(self, symbol: str, side: OrderSide, quantity: int, take_profit: Decimal, stop_loss: Decimal,
                      take_profit_id: str | None, stop_loss_id: str | None, combo_id: str | None,
                      submit: Callable[..., PaperOrder] | None = None) -> tuple[PaperOrder, PaperOrder]:
        place = submit or self.submit_order
        combo = combo_id or f"combo-{self._next_order_id}"
        target = place(symbol, side, quantity, OrderType.LIMIT, limit_price=float(take_profit),
                       time_in_force="GTC", client_order_id=take_profit_id)
        try:
            stop = place(symbol, side, quantity, OrderType.STOP, stop_price=float(stop_loss),
                         time_in_force="GTC", client_order_id=stop_loss_id)
        except BaseException:
            # Webull places the pair in one request: a refused stop-loss never leaves its take-profit working.
            self.cancel_order(target.order_id)
            raise
        target.combo_id = stop.combo_id = combo
        target.leg, stop.leg = TAKE_PROFIT_LEG, STOP_LOSS_LEG
        return target, stop

    def _settle_combo(self, order: PaperOrder) -> None:
        """One-cancels-other: a leg's fills shrink its sibling, and a complete leg cancels it."""
        if order.combo_id is None:
            return
        remaining = order.quantity - order.filled_quantity if order.status is OrderStatus.OPEN else 0
        for sibling in self.orders.values():
            if sibling is order or sibling.combo_id != order.combo_id or sibling.status is not OrderStatus.OPEN:
                continue
            if remaining <= 0:
                sibling.status = OrderStatus.CANCELED
            elif sibling.quantity - sibling.filled_quantity > remaining:
                sibling.quantity = sibling.filled_quantity + remaining

    def get_positions(self) -> dict[str, Position]:
        return dict(self.positions)

    def get_position(self, symbol: str) -> Position | None:
        return self.positions.get(symbol.upper())

    def get_latest_quote(self, symbol: str) -> Quote | None:
        return self.last_quotes.get(symbol.upper())

    def cancel_order(self, order_id: int) -> PaperOrder | None:
        order = self.orders.get(order_id)
        if order is None:
            return None
        if order.status is OrderStatus.OPEN:
            order.status = OrderStatus.CANCELED
        return order

    def replace_stop_order(self, order_id: int, stop_price: Decimal) -> PaperOrder:
        order = self.orders[order_id]
        if order.order_type is not OrderType.STOP or order.status is not OrderStatus.OPEN or order.stop_triggered:
            raise ValueError("only a working, untriggered stop can be tightened")
        if not stop_price.is_finite() or stop_price <= 0 or order.stop_price is None:
            raise ValueError("a finite positive stop price is required")
        if (stop_price > order.stop_price if order.side is OrderSide.BUY else stop_price < order.stop_price):
            raise ValueError("a protective stop cannot be loosened")
        order.stop_price = stop_price
        order.pending_stop_price = None
        return order

    def process_quote(self, quote: Quote) -> list[PaperOrder]:
        self.last_quotes[quote.symbol.upper()] = quote
        filled: list[PaperOrder] = []
        for order in list(self.orders.values()):
            if order.status is not OrderStatus.OPEN or order.symbol != quote.symbol.upper():
                continue
            if order.leg or order.order_id in self._paper_covers:
                # A competing leg might have closed part or all of the position.
                position = self.get_position(order.symbol)
                held = position.quantity if position else 0
                closing = -held if order.side is OrderSide.BUY else held
                if closing <= 0:
                    self.cancel_order(order.order_id)
                    self._settle_combo(order)
                    continue
                order.quantity = min(order.quantity, closing)
            fill_price = self._fill_price(order, quote)
            if fill_price is None:
                continue
            self._apply_fill(order, fill_price)
            filled.append(order)
            self._settle_combo(order)
            if order.side is OrderSide.SELL and order.time_in_force != "GTC":
                self._cancel_other_open_exits(order)
        return filled

    def _fill_price(self, order: PaperOrder, quote: Quote) -> Decimal | None:
        if order.order_type is OrderType.MARKET:
            if order.side is OrderSide.BUY:
                return quote.ask
            return quote.bid  # SELL and SHORT both cross at the bid
        if order.order_type is OrderType.LIMIT:
            if order.side is OrderSide.BUY and quote.ask <= order.limit_price:
                return quote.ask
            if order.side is OrderSide.SELL and quote.bid >= order.limit_price:
                return quote.bid
            if order.side is OrderSide.SHORT and quote.bid >= order.limit_price:
                return quote.bid
        if order.order_type is OrderType.STOP:
            if order.stop_triggered:
                return quote.ask if order.side is OrderSide.BUY else quote.bid
            trigger = quote.last
            if quote.reference_price_basis == WEBULL_DEPTH_BASIS:
                trigger = quote.ask if order.side is OrderSide.BUY else quote.bid
            if order.side is OrderSide.BUY and trigger >= order.stop_price:
                order.stop_triggered = True
                return quote.ask
            if order.side is OrderSide.SELL and trigger <= order.stop_price:
                order.stop_triggered = True
                return quote.bid
            if order.side is OrderSide.SHORT and trigger <= order.stop_price:
                order.stop_triggered = True
                return quote.bid
        return None

    def _apply_fill(self, order: PaperOrder, fill_price: Decimal) -> None:
        position = self.positions.setdefault(order.symbol, Position())
        if order.side is OrderSide.BUY:
            if position.quantity < 0:
                # Buy-to-cover a short position.
                cover = min(order.quantity, -position.quantity)
                order.quantity = cover
                self.cash -= fill_price * cover
                self.realized_pnl += (position.average_price - fill_price) * cover
                position.quantity += cover
                if position.quantity == 0:
                    position.average_price = Decimal("0")
            else:
                total_cost = fill_price * order.quantity
                if total_cost > self.cash:
                    raise ValueError("paper account has insufficient cash")
                self.cash -= total_cost
                total_quantity = position.quantity + order.quantity
                position.average_price = (
                    (position.average_price * position.quantity) + total_cost
                ) / total_quantity
                position.quantity = total_quantity
        elif order.side is OrderSide.SHORT:
            # Open/add to a short: proceeds credited, quantity goes negative.
            if position.quantity > 0:
                raise ValueError("paper short cannot offset an existing long")
            self.cash += fill_price * order.quantity
            existing = -position.quantity
            total_quantity = existing + order.quantity
            position.average_price = (
                (position.average_price * existing) + (fill_price * order.quantity)
            ) / total_quantity
            position.quantity = -total_quantity
        else:
            if order.quantity > position.quantity:
                raise ValueError("paper account cannot sell more than the position")
            self.cash += fill_price * order.quantity
            self.realized_pnl += (fill_price - position.average_price) * order.quantity
            position.quantity -= order.quantity
            if position.quantity == 0:
                position.average_price = Decimal("0")
        order.status = OrderStatus.FILLED
        order.fill_price = fill_price
        order.filled_quantity = order.quantity

    def _cancel_other_open_exits(self, filled_order: PaperOrder) -> None:
        for order in self.orders.values():
            if (
                order.order_id != filled_order.order_id
                and order.symbol == filled_order.symbol
                and order.side in (OrderSide.SELL, OrderSide.BUY)
                and order.status is OrderStatus.OPEN
            ):
                order.status = OrderStatus.CANCELED

    @staticmethod
    def _decimal_or_none(value: float | None) -> Decimal | None:
        return Decimal(str(value)) if value is not None else None
