from __future__ import annotations

import logging
import os
import re
import uuid
from collections import deque
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from time import monotonic
from typing import Any, Mapping, Protocol, runtime_checkable

from .paper import (STOP_LOSS_LEG, TAKE_PROFIT_LEG, WEBULL_DEPTH_BASIS, OrderSide, OrderStatus, OrderType,
                    PaperOrder, Position, Quote, reserved_covers)
from .placement import retry_delay


@dataclass(frozen=True)
class OrderPreview:
    symbol: str
    side: OrderSide
    quantity: int
    order_type: OrderType
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    dry_run: bool = True
    sandbox_mode: bool = True
    estimated_fill_price: Decimal | None = None


def _load_dotenv_file(env_file: str | Path | None = None) -> dict[str, str]:
    path = Path(env_file) if env_file else Path.cwd() / ".env"
    values: dict[str, str] = {}
    if not path.exists():
        return values
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip("\"'")
    return values


@dataclass(frozen=True)
class WebullSessionConfig:
    api_key: str | None = None
    api_secret: str | None = None
    account_id: str | None = None
    sandbox_mode: bool = True
    live_mode: bool = False
    account_suffix: str | None = None

    def __post_init__(self) -> None:
        if self.live_mode and self.sandbox_mode:
            raise ValueError("live_mode and sandbox_mode cannot both be true")
        if self.live_mode and not (self.api_key and self.api_secret and self.account_id):
            raise ValueError("live_mode requires api_key, api_secret, and account_id")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WebullSessionConfig":
        data = os.environ if env is None else dict(env)
        dotenv_values = _load_dotenv_file()
        merged = {**dotenv_values, **data}
        return cls(
            api_key=merged.get("WEBULL_API_KEY"),
            api_secret=merged.get("WEBULL_API_SECRET"),
            account_id=merged.get("WEBULL_ACCOUNT_ID"),
            sandbox_mode=True,
            live_mode=False,
            account_suffix=normalize_account_suffix(merged.get("WEBULL_ACCOUNT_SUFFIX")),
        )


def normalize_account_suffix(value: str | None) -> str | None:
    """Uppercase the required account-ending text; blank means no suffix is enforced."""
    return (value or "").strip().upper() or None


def _account_matches_suffix(account: Mapping[str, Any], suffix: str) -> bool:
    return any(str(account.get(field) or "").upper().endswith(suffix) for field in ("account_id", "account_number"))


def _tail(value: Any) -> str:
    text = str(value or "")
    return f"...{text[-4:]}" if text else "unavailable"


WEBULL_REGION = "us"
WEBULL_SANDBOX_ENDPOINT = "api.sandbox.webull.com"
US_STOCK_CATEGORY = "US_STOCK"
US_MARKET = "US"
EQUITY_INSTRUMENT = "EQUITY"
NORMAL_COMBO = "NORMAL"
QTY_ENTRUST = "QTY"
VALID_TRADING_SESSIONS = {"CORE", "ALL", "NIGHT"}
MAX_OPEN_ORDER_PAGES = 100

WEBULL_ORDER_TYPES = {
    OrderType.MARKET: "MARKET",
    OrderType.LIMIT: "LIMIT",
    OrderType.STOP: "STOP_LOSS",
}

WEBULL_STATUS_MAP = {
    "FILLED": OrderStatus.FILLED,
    "CANCELLED": OrderStatus.CANCELED,
    "CANCELED": OrderStatus.CANCELED,
    "REJECTED": OrderStatus.CANCELED,
    "FAILED": OrderStatus.CANCELED,
    "EXPIRED": OrderStatus.CANCELED,
}


def _round_to_tick(price: float | Decimal) -> Decimal:
    """Round a price to Webull's tick size: 0.01 for >= $1, 0.0001 for sub-$1."""
    value = Decimal(str(price))
    tick = Decimal("0.01") if value >= 1 else Decimal("0.0001")
    return value.quantize(tick)


@dataclass
class WebullSdkSession:
    """Authenticated Webull SDK clients bound to the sandbox endpoint."""

    trade_client: Any
    data_client: Any
    account_id: str | None = None
    account_suffix: str | None = None


class CoverCheckFailed(RuntimeError):
    """The adapter could not verify unreserved short shares. No buy request was sent."""


@runtime_checkable
class BrokerAdapter(Protocol):
    """Common broker contract that keeps strategy code independent of the execution backend."""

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
        ...

    def get_positions(self) -> dict[str, Position]:
        ...

    def submit_position_bracket(
        self, symbol: str, side: OrderSide, quantity: int, *,
        take_profit: Decimal, stop_loss: Decimal,
        take_profit_id: str | None = None, stop_loss_id: str | None = None,
        combo_id: str | None = None,
    ) -> tuple[PaperOrder, PaperOrder]:
        ...

    def get_position(self, symbol: str) -> Position | None:
        ...

    def get_latest_quote(self, symbol: str) -> Quote | None:
        ...

    def cancel_order(self, order_id: int) -> PaperOrder | None:
        ...

    def replace_stop_order(self, order_id: int, stop_price: Decimal) -> PaperOrder:
        ...


class WebullSandboxBroker:
    """Webull OpenAPI adapter for sandbox quotes, positions and simulated orders only."""

    def __init__(
        self,
        session: WebullSdkSession | None = None,
        *,
        config: WebullSessionConfig | None = None,
        sandbox_mode: bool = True,
        live_mode: bool = False,
    ) -> None:
        resolved_config = config or WebullSessionConfig.from_env()
        if live_mode:
            resolved_config = replace(resolved_config, sandbox_mode=False, live_mode=True)
        else:
            resolved_config = replace(resolved_config, sandbox_mode=sandbox_mode, live_mode=False)

        self.session = session
        self.config = resolved_config
        self.sandbox_mode = resolved_config.sandbox_mode
        self.live_mode = resolved_config.live_mode
        self._quote_cache: dict[str, Quote] = {}
        self.opening_strategy = False
        self.reset_depth_budget()
        self._invalid_quote_symbols: set[str] = set()
        self._resolved_account_id: str | None = None
        self._last_order_history_lookup_at = 0.0
        self._orders: dict[int, PaperOrder] = {}
        self._short_snapshot: tuple[float, dict[str, int]] | None = None
        self._next_order_id = 1

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "WebullSandboxBroker":
        return cls(config=WebullSessionConfig.from_env(env))

    def connect(
        self,
        *,
        api_key: str | None = None,
        api_secret: str | None = None,
        account_id: str | None = None,
        sandbox_mode: bool = True,
        live_mode: bool = False,
    ) -> "WebullSandboxBroker":
        self.config = WebullSessionConfig(
            api_key=api_key or self.config.api_key,
            api_secret=api_secret or self.config.api_secret,
            account_id=account_id or self.config.account_id,
            sandbox_mode=sandbox_mode,
            live_mode=live_mode,
            account_suffix=self.config.account_suffix,
        )
        self.sandbox_mode = self.config.sandbox_mode
        self.live_mode = self.config.live_mode
        self.session = self._build_sdk_session()
        self._resolved_account_id = None
        self._orders = {}
        self._short_snapshot = None
        self._next_order_id = 1
        return self

    def _build_sdk_session(self) -> WebullSdkSession:
        if self.live_mode:
            raise RuntimeError("live_mode is intentionally disabled until sandbox validation is complete")
        if not self.config.api_key or not self.config.api_secret:
            raise ValueError("connect() requires api_key and api_secret")

        try:
            from webull.core.client import ApiClient
            from webull.data.data_client import DataClient
            from webull.trade.trade_client import TradeClient
        except ImportError as exc:
            raise RuntimeError(
                "Install the official SDK first: pip install webull-openapi-python-sdk"
            ) from exc

        api_client = ApiClient(self.config.api_key, self.config.api_secret, WEBULL_REGION)
        api_client.add_endpoint(WEBULL_REGION, WEBULL_SANDBOX_ENDPOINT)
        return WebullSdkSession(
            trade_client=TradeClient(api_client),
            data_client=DataClient(api_client),
            account_id=self.config.account_id,
            account_suffix=self.config.account_suffix,
        )

    def _resolve_account_id(self) -> str:
        self._require_session()
        if self._resolved_account_id:
            return self._resolved_account_id

        response = self.session.trade_client.account_v2.get_account_list()
        accounts = _payload_records(response)
        configured = self.session.account_id
        suffix = normalize_account_suffix(getattr(self.session, "account_suffix", None))
        chosen = next(
            (a for a in accounts if configured and str(a.get("account_id")) == str(configured)),
            None,
        )
        if configured and chosen is None:
            raise RuntimeError("Configured Webull sandbox account ID is not available for these API credentials")
        if not configured and suffix:
            matches = [a for a in accounts if _account_matches_suffix(a, suffix)]
            if len(matches) != 1:
                raise RuntimeError(f"Expected exactly one Webull sandbox account ending in {suffix}; found {len(matches)}")
            chosen = matches[0]
        elif not configured and len(accounts) > 1:
            raise RuntimeError("Multiple sandbox accounts; set WEBULL_ACCOUNT_ID explicitly")
        if chosen is None and accounts:
            chosen = accounts[0]
        if chosen and suffix and not _account_matches_suffix(chosen, suffix):
            raise RuntimeError(f"Webull sandbox account does not end with the required {suffix}; trading blocked")
        account_id = str(chosen.get("account_id")) if chosen else ""
        if not account_id:
            raise RuntimeError("No sandbox accounts are available for this API key")
        self._resolved_account_id = account_id
        return account_id

    def list_accounts(self) -> list[dict[str, Any]]:
        """Masked descriptions (last four characters only) of every account these credentials can see."""
        self._require_session()
        accounts = _payload_records(self.session.trade_client.account_v2.get_account_list())
        return [
            {
                "account_id": _tail(item.get("account_id")),
                "account_number": _tail(item.get("account_number")),
                "account_type": str(item.get("account_type") or "UNKNOWN").upper(),
                "selected": self._resolved_account_id is not None and str(item.get("account_id")) == self._resolved_account_id,
            }
            for item in accounts
        ]

    def assert_margin_account(self) -> None:
        self._require_session()
        if not self.session.account_id:
            raise RuntimeError("Shorting requires an explicit WEBULL_ACCOUNT_ID for the sandbox margin account")
        account_id = self._resolve_account_id()
        response = self.session.trade_client.account_v2.get_account_list()
        accounts = _payload_records(response)
        account = next((item for item in accounts if str(item.get("account_id")) == account_id), None)
        if account is None or str(account.get("account_type", "")).upper() != "MARGIN":
            raise RuntimeError("Configured sandbox account is not confirmed as MARGIN; shorting blocked")

    def _validate_order_params(
        self,
        symbol: str,
        quantity: int,
        order_type: OrderType,
        limit_price: float | Decimal | None,
        stop_price: float | Decimal | None,
    ) -> str:
        if not symbol or not symbol.strip():
            raise ValueError("symbol is required")
        if type(quantity) is not int or quantity < 1:
            raise ValueError("quantity must be positive whole shares")
        if order_type is OrderType.LIMIT and limit_price is None:
            raise ValueError("limit_price is required for limit orders")
        if order_type is OrderType.STOP and stop_price is None:
            raise ValueError("stop_price is required for stop orders")
        return symbol.strip().upper()

    def _build_order_payload(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: OrderType,
        *,
        limit_price: float | None = None,
        stop_price: float | None = None,
        client_order_id: str | None = None,
        trading_session: str = "CORE",
        time_in_force: str = "DAY",
    ) -> dict[str, Any]:
        ticker = self._validate_order_params(symbol, quantity, order_type, limit_price, stop_price)
        session = trading_session.upper()
        if session not in VALID_TRADING_SESSIONS:
            raise ValueError(f"trading_session must be one of {sorted(VALID_TRADING_SESSIONS)}")
        if session == "NIGHT" and order_type is not OrderType.LIMIT:
            raise ValueError("overnight (NIGHT) orders must be LIMIT orders")
        if order_type is OrderType.MARKET and session != "CORE":
            raise ValueError("market orders require CORE")
        if order_type is OrderType.STOP and session != "CORE":
            raise ValueError("Webull stop orders require CORE; extended-hours stops are not supported")
        if time_in_force not in ("DAY", "GTC"):
            raise ValueError("time_in_force must be DAY or GTC")
        if order_type in (OrderType.LIMIT, OrderType.STOP):
            value = Decimal(str(limit_price if order_type is OrderType.LIMIT else stop_price))
            if not value.is_finite() or value <= 0 or _round_to_tick(value) <= 0:
                raise ValueError(f"{order_type.value.lower()} price must be finite and positive after rounding")
        payload: dict[str, Any] = {
            "client_order_id": client_order_id or uuid.uuid4().hex,
            "combo_type": NORMAL_COMBO,
            "symbol": ticker,
            "instrument_type": EQUITY_INSTRUMENT,
            "market": US_MARKET,
            "order_type": WEBULL_ORDER_TYPES[order_type],
            "quantity": str(quantity),
            "side": side.value,
            "time_in_force": time_in_force,
            "support_trading_session": session,
            "entrust_type": QTY_ENTRUST,
        }
        if order_type is OrderType.LIMIT:
            payload["limit_price"] = str(_round_to_tick(limit_price))
        if order_type is OrderType.STOP:
            payload["stop_price"] = str(_round_to_tick(stop_price))
        return payload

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
        self._require_session()
        if self.live_mode:
            raise RuntimeError("live order submission is intentionally disabled")

        payload = self._build_order_payload(
            symbol,
            side,
            quantity,
            order_type,
            limit_price=limit_price,
            stop_price=stop_price,
            trading_session=trading_session,
            time_in_force=time_in_force,
            client_order_id=client_order_id,
        )
        if self.opening_strategy and side is OrderSide.BUY and order_type is OrderType.STOP and time_in_force == "GTC":
            self._check_cover(payload["symbol"], quantity)
        response = self.session.trade_client.order_v3.place_order(
            self._resolve_account_id(), [payload]
        )
        _check_placement(response, "order")
        # HTTP success alone is never confirmation of a fill. Reject a
        # contradictory acknowledgement without classifying it as retryable.
        _check_order_receipt(response, payload["client_order_id"])

        order = PaperOrder(
            order_id=self._next_order_id,
            symbol=payload["symbol"],
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=Decimal(payload["limit_price"]) if "limit_price" in payload else None,
            stop_price=Decimal(payload["stop_price"]) if "stop_price" in payload else None,
            client_order_id=payload["client_order_id"],
            trading_session=trading_session,
            time_in_force=time_in_force,
        )
        self._orders[order.order_id] = order
        self._next_order_id += 1
        return order

    def submit_bracket(
        self,
        symbol: str,
        quantity: int,
        *,
        target_price: float,
        stop_price: float,
        trading_session: str = "CORE",
    ) -> PaperOrder:
        """Place an atomic OTOCO bracket: buy entry + take-profit + stop-loss legs.

        The exit legs ride with the entry natively at Webull, so the position is
        protected even if the loop is offline when the price crosses a level.
        Returns the MASTER entry order.
        """
        self._require_session()
        if self.live_mode:
            raise RuntimeError("live order submission is intentionally disabled")
        target, stop = Decimal(str(target_price)), Decimal(str(stop_price))
        if not (target.is_finite() and stop.is_finite() and _round_to_tick(target) > _round_to_tick(stop) > 0):
            raise ValueError("long bracket prices must be positive and ordered after rounding")
        if trading_session.upper() == "NIGHT":
            raise ValueError("overnight (NIGHT) orders must be LIMIT orders; brackets use a market entry")

        ticker = self._validate_order_params(symbol, quantity, OrderType.MARKET, None, None)
        combo_id = uuid.uuid4().hex
        base = {
            "symbol": ticker,
            "instrument_type": EQUITY_INSTRUMENT,
            "market": US_MARKET,
            "quantity": str(quantity),
            "time_in_force": "DAY",
            "support_trading_session": trading_session.upper(),
            "entrust_type": QTY_ENTRUST,
        }
        entry = {
            **base,
            "client_order_id": uuid.uuid4().hex,
            "combo_type": "MASTER",
            "order_type": "MARKET",
            "side": "BUY",
        }
        take_profit = {
            **base,
            "client_order_id": uuid.uuid4().hex,
            "combo_type": "STOP_PROFIT",
            "order_type": "LIMIT",
            "limit_price": str(_round_to_tick(target_price)),
            "side": "SELL",
        }
        stop_loss = {
            **base,
            "client_order_id": uuid.uuid4().hex,
            "combo_type": "STOP_LOSS",
            "order_type": "STOP_LOSS",
            "stop_price": str(_round_to_tick(stop_price)),
            "side": "SELL",
        }

        response = self.session.trade_client.order_v3.place_order(
            self._resolve_account_id(),
            [entry, take_profit, stop_loss],
            client_combo_order_id=combo_id,
        )
        _check_placement(response, "bracket")
        _verify_combo_receipt(response, combo_id)

        order = PaperOrder(
            order_id=self._next_order_id,
            symbol=ticker,
            side=OrderSide.BUY,
            quantity=quantity,
            order_type=OrderType.MARKET,
            client_order_id=entry["client_order_id"],
        )
        self._orders[order.order_id] = order
        self._next_order_id += 1
        return order

    def _check_cover(self, symbol: str, quantity: int) -> None:
        """An equity BUY OCO can open a long, so verify a current short and reserve each group once.

        Reuse the monitor's immediately preceding positions read to respect the account API quota.
        A new sync, a fill, a reconnect, a failed read or two seconds of age invalidate it.
        """
        snapshot = self._short_snapshot
        if snapshot is None or not 0 <= monotonic() - snapshot[0] < 2:
            try:
                self.get_positions()
            except Exception as error:
                raise CoverCheckFailed("short position check unavailable; no cover submitted") from error
            snapshot = self._short_snapshot
        if snapshot is None or quantity + reserved_covers(self._orders.values(), symbol) > snapshot[1].get(symbol, 0):
            raise CoverCheckFailed("cover exceeds verified unreserved short position; no cover submitted")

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
        """Close an existing long with a SELL TP/SL pair or a verified short with a BUY OCO pair.

        Webull documents the standalone STOP_PROFIT/STOP_LOSS combination for SELL only.
        Equity OCO accepts LIMIT and STOP_LOSS buys. Neither pair opens a new MASTER order.
        Returns (take-profit, stop-loss) for separate acknowledgement and fill tracking.
        """
        self._require_session()
        if self.live_mode:
            raise RuntimeError("live order submission is intentionally disabled")
        if side is not OrderSide.SELL and side is not OrderSide.BUY:
            raise ValueError("a position bracket closes a long (SELL) or covers a short (BUY)")
        if type(quantity) is not int:
            raise ValueError("a position bracket requires a whole share quantity")
        ticker = self._validate_order_params(symbol, quantity, OrderType.LIMIT, take_profit, stop_loss)
        if not (take_profit.is_finite() and stop_loss.is_finite() and take_profit > 0 and stop_loss > 0):
            raise ValueError("bracket prices must be finite and positive")
        take_profit, stop_loss = _round_to_tick(take_profit), _round_to_tick(stop_loss)
        if min(take_profit, stop_loss) <= 0:
            raise ValueError("bracket prices must be positive after tick rounding")
        if (take_profit <= stop_loss) if side is OrderSide.SELL else (take_profit >= stop_loss):
            raise ValueError("a take-profit must sit on the profitable side of its stop-loss")
        combo = combo_id or uuid.uuid4().hex
        take_profit_id = take_profit_id or uuid.uuid4().hex
        stop_loss_id = stop_loss_id or uuid.uuid4().hex
        ids = (combo, take_profit_id, stop_loss_id)
        if any(not isinstance(key, str) or not key.strip() or len(key) > 32 for key in ids) or len(set(ids)) != 3:
            raise ValueError("bracket client IDs must be distinct and 1 to 32 characters long")
        base = {
            "symbol": ticker,
            "instrument_type": EQUITY_INSTRUMENT,
            "market": US_MARKET,
            "quantity": str(quantity),
            "side": side.value,
            "time_in_force": "GTC",
            "support_trading_session": "CORE",
            "entrust_type": QTY_ENTRUST,
        }
        cover = side is OrderSide.BUY
        if cover:
            self._check_cover(ticker, quantity)
        target = {**base, "client_order_id": take_profit_id, "combo_type": "OCO" if cover else "STOP_PROFIT",
                  "order_type": "LIMIT", "limit_price": str(take_profit)}
        stop = {**base, "client_order_id": stop_loss_id, "combo_type": "OCO" if cover else "STOP_LOSS",
                "order_type": "STOP_LOSS", "stop_price": str(stop_loss)}
        response = self.session.trade_client.order_v3.place_order(
            self._resolve_account_id(), [target, stop], client_combo_order_id=combo
        )
        _check_placement(response, "bracket")
        # An ambiguous success is unsafe to retry. Leave the caller's persisted
        # intents in place for reconciliation, just as for a timed-out write.
        _verify_combo_receipt(response, combo)
        legs = []
        for payload, order_type, leg in ((target, OrderType.LIMIT, TAKE_PROFIT_LEG), (stop, OrderType.STOP, STOP_LOSS_LEG)):
            order = PaperOrder(
                order_id=self._next_order_id,
                symbol=ticker,
                side=side,
                quantity=quantity,
                order_type=order_type,
                limit_price=Decimal(payload["limit_price"]) if "limit_price" in payload else None,
                stop_price=Decimal(payload["stop_price"]) if "stop_price" in payload else None,
                client_order_id=payload["client_order_id"],
                trading_session="CORE",
                time_in_force="GTC",
                combo_id=combo,
                leg=leg,
            )
            self._orders[order.order_id] = order
            self._next_order_id += 1
            legs.append(order)
        return legs[0], legs[1]

    def preview_order_remote(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: OrderType,
        *,
        limit_price: float | None = None,
        stop_price: float | None = None,
        trading_session: str = "CORE",
    ) -> dict[str, Any]:
        """Ask the Webull sandbox for a real cost/fee estimate without placing the order."""
        self._require_session()
        if self.live_mode:
            raise RuntimeError("live order preview is intentionally disabled")

        payload = self._build_order_payload(
            symbol,
            side,
            quantity,
            order_type,
            limit_price=limit_price,
            stop_price=stop_price,
            trading_session=trading_session,
        )
        response = self.session.trade_client.order_v3.preview_order(
            self._resolve_account_id(), [payload]
        )
        status = getattr(response, "status_code", None)
        if status != 200:
            raise RuntimeError(f"Webull sandbox order preview failed with HTTP {status}")
        data = response.json()
        return data if isinstance(data, dict) else {"data": data}

    def preview_order(
        self,
        symbol: str,
        side: OrderSide,
        quantity: int,
        order_type: OrderType,
        *,
        limit_price: float | None = None,
        stop_price: float | None = None,
    ) -> OrderPreview:
        ticker = self._validate_order_params(symbol, quantity, order_type, limit_price, stop_price)

        estimated = Decimal(str(limit_price if limit_price is not None else stop_price if stop_price is not None else 0.0))
        return OrderPreview(
            symbol=ticker,
            side=side,
            quantity=quantity,
            order_type=order_type,
            limit_price=Decimal(str(limit_price)) if limit_price is not None else None,
            stop_price=Decimal(str(stop_price)) if stop_price is not None else None,
            dry_run=True,
            sandbox_mode=self.sandbox_mode,
            estimated_fill_price=estimated if estimated != Decimal("0") else None,
        )

    def get_positions(self) -> dict[str, Position]:
        self._require_session()
        self._short_snapshot = None
        response = self.session.trade_client.account_v2.get_account_position(self._resolve_account_id())
        _check_order_throttle(response)
        positions: dict[str, Position] = {}
        short_equities: dict[str, int] = {}
        for record in _payload_records(response, strict=True):
            symbol = str(record.get("symbol") or record.get("ticker") or "").upper()
            quantity = _decimal_field(record, "quantity", "position", "qty")
            if not symbol or symbol in positions or not quantity.is_finite() or quantity != quantity.to_integral_value():
                raise RuntimeError("Invalid broker position response; account verification blocked")
            positions[symbol] = Position(
                quantity=int(quantity),
                average_price=_decimal_field(
                    record, "average_price", "avg_price", "cost_price", "avg_cost", default=Decimal("0")
                ),
            )
            if quantity < 0 and record.get("instrument_type", EQUITY_INSTRUMENT) == EQUITY_INSTRUMENT:
                short_equities[symbol] = -int(quantity)
        self._short_snapshot = monotonic(), short_equities
        return positions

    def get_position(self, symbol: str) -> Position | None:
        return self.get_positions().get(symbol.upper())

    def get_latest_quote(self, symbol: str) -> Quote | None:
        ticker = symbol.upper()
        if getattr(self, "daily_peak_mode", False):
            return self.get_execution_quote(ticker)
        if self.session is None:
            return self._quote_cache.get(ticker)
        response = self.session.data_client.market_data.get_snapshot(ticker, US_STOCK_CATEGORY)
        records = _payload_records(response)
        if not records:
            return self._quote_cache.get(ticker)
        quote = _quote_from_snapshot(records[0])
        self._quote_cache[quote.symbol] = quote
        return quote

    def get_execution_quote(self, symbol: str) -> Quote | None:
        """Request the timestamped book; never substitute a cached snapshot or screener estimate."""
        try:
            return self._get_session_quote(symbol.upper())
        except Exception as error:
            if not getattr(self, "opening_strategy", False) or not is_rate_limit_error(error):
                raise
            delay = max(60, retry_delay(error, 1, datetime.now(timezone.utc)))
            self._depth_retry_at = monotonic() + delay
            logging.getLogger("god_help_tradebot").warning(
                "[depth_wait] depth endpoint throttled; pausing book requests for %gs, continuing order reconciliation",
                delay)
            return None

    def reset_depth_budget(self) -> None:
        self._depth_requests: deque[float] = deque()
        self._depth_retry_at = 0.0
        self._depth_warning_at = 0.0

    def depth_available(self, reserve: int = 0) -> bool:
        """Webull sandbox allows 30 depth requests per rolling minute across all consumers."""
        if not getattr(self, "opening_strategy", False):
            return True
        if not hasattr(self, "_depth_requests"):
            self.reset_depth_budget()
        clock = monotonic()
        while self._depth_requests and self._depth_requests[0] <= clock - 60:
            self._depth_requests.popleft()
        return clock >= self._depth_retry_at and len(self._depth_requests) < 29 - reserve

    def _get_session_quote(self, ticker: str) -> Quote | None:
        from datetime import datetime
        from .orderflow import depth_quote_time
        from .schedule import EASTERN, equity_order_session

        now = datetime.now(EASTERN)
        session = equity_order_session(now)
        if self.session is None or session == "CLOSED":
            return None
        if getattr(self, "opening_strategy", False):
            if not self.depth_available(reserve=19 if session != "CORE" else 0):
                if monotonic() >= self._depth_warning_at:
                    logging.getLogger("god_help_tradebot").warning("[depth_wait] book budget exhausted; no stale substitution")
                    self._depth_warning_at = monotonic() + 30
                return None
            self._depth_requests.append(monotonic())
        response = self.session.data_client.market_data.get_quotes(
            ticker, US_STOCK_CATEGORY, depth=1, overnight_required=session == "NIGHT",
        )
        _check_order_throttle(response)
        if response.status_code != 200:
            raise RuntimeError(f"Webull quote request failed; HTTP Status: {response.status_code}")
        payload = response.json()
        if isinstance(payload, dict) and isinstance(payload.get("data"), (dict, list)):
            payload = payload["data"]
        if isinstance(payload, list):
            payload = payload[0] if payload else {}
        if not isinstance(payload, dict):
            return None
        basic = payload.get("basic", {})
        if not isinstance(basic, dict):
            return None
        if str(payload.get("symbol") or basic.get("symbol") or "").upper() != ticker:
            return None
        timestamp = depth_quote_time(payload)
        if timestamp is None or not 0 <= (datetime.now(EASTERN) - timestamp).total_seconds() <= 30:
            return None
        bids = payload.get("bids", [])
        asks = payload.get("asks", [])
        if not all(isinstance(side, list) and side and isinstance(side[0], dict) for side in (bids, asks)):
            return None
        try:
            bid = _decimal_field(bids[0], "price")
            ask = _decimal_field(asks[0], "price")
            bid_size = _optional_decimal_field(bids[0], "size")
            ask_size = _optional_decimal_field(asks[0], "size")
            last = _optional_decimal_field(payload, "last", "last_price")
        except (InvalidOperation, ValueError):
            return None
        if not bid.is_finite() or not ask.is_finite() or not 0 < bid <= ask:
            return None
        traded = last is not None and last.is_finite() and last > 0
        return Quote(ticker, bid, ask, last if traded else (bid + ask) / 2,
                     bid_volume=bid_size, ask_volume=ask_size, asof=timestamp,
                     reference_price_basis="observed_trade" if traded else WEBULL_DEPTH_BASIS)

    def get_latest_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Fetch snapshots for many symbols in one batched request (max 100 per call)."""
        tickers = list(dict.fromkeys(s.upper() for s in symbols if s and s.strip()))
        if not tickers or self.session is None:
            return {}
        peak_mode = getattr(self, "daily_peak_mode", False)
        options = {"extend_hour_required": True} if peak_mode else {}
        night = False
        if peak_mode:
            from datetime import datetime
            from .schedule import EASTERN, equity_order_session

            if equity_order_session(datetime.now(EASTERN)) == "NIGHT":
                # Adds the ovn_* overnight book (ovn_bid/ovn_ask/sizes, ovn_price, ovn_change_ratio,
                # ovn_volume) alongside the regular bid/ask, which overnight is the stale after-hours book.
                options["overnight_required"] = True
                night = True
        response = self.session.data_client.market_data.get_snapshot(tickers, US_STOCK_CATEGORY, **options)
        quotes: dict[str, Quote] = {}
        for record in _payload_records(response):
            try:
                quote = _quote_from_snapshot(record, require_spread=peak_mode, overnight_book=night)
            except ValueError:
                continue
            quotes[quote.symbol] = quote
            self._quote_cache[quote.symbol] = quote
        return quotes

    def overnight_supported(self, symbols: list[str]) -> dict[str, bool]:
        """Webull's per-instrument overnight (20:00-04:00) eligibility, cached per trading period.

        Conservative: a symbol is eligible only when an instrument row says
        overnight_trading_supported is True; missing rows and failed lookups are
        False. Rate limits propagate so the loop backs off.
        """
        from datetime import datetime
        from .schedule import EASTERN, trading_period_day

        tickers = list(dict.fromkeys(s.upper() for s in symbols if s and s.strip()))
        period = trading_period_day(datetime.now(EASTERN))
        cache = getattr(self, "_overnight_cache", None)
        if cache is None or cache[0] != period:
            cache = (period, {})
            self._overnight_cache = cache
        known = cache[1]
        missing = [ticker for ticker in tickers if ticker not in known]
        import time as _time
        if missing and self.session is not None and _time.monotonic() >= getattr(self, "_overnight_retry_at", 0.0):
            for start in range(0, len(missing), 100):
                batch = missing[start:start + 100]
                try:
                    response = self.session.data_client.instrument.get_instrument(",".join(batch), US_STOCK_CATEGORY)
                    if getattr(response, "status_code", 200) == 429:
                        raise RuntimeError("HTTP Status: 429; instrument lookup rate limited")
                    records = _payload_records(response)
                except Exception as exc:
                    if is_rate_limit_error(exc):
                        raise
                    import logging
                    self._overnight_retry_at = _time.monotonic() + 60
                    logging.getLogger("god_help_tradebot").warning(
                        "[overnight_lookup_error] symbols=%s code=%s; treated as not overnight-eligible; retry in 60s",
                        len(batch), webull_error_code(exc),
                    )
                    break
                eligible = {str(record.get("symbol") or "").upper() for record in records
                            if record.get("overnight_trading_supported") is True}
                known.update({ticker: ticker in eligible for ticker in batch})
        return {ticker: known.get(ticker, False) for ticker in tickers}

    def set_quote(self, quote: Quote) -> Quote:
        self._quote_cache[quote.symbol.upper()] = quote
        return quote

    def cancel_order(self, order_id: int | str) -> PaperOrder | None:
        """Cancel an open sandbox order by local order id or Webull client_order_id."""
        self._require_session()
        if self.live_mode:
            raise RuntimeError("live order cancellation is intentionally disabled")

        if isinstance(order_id, int):
            order = self._orders.get(order_id)
            if order is None or not order.client_order_id:
                return None
            client_order_id = order.client_order_id
        else:
            client_order_id = order_id
            order = next(
                (o for o in self._orders.values() if o.client_order_id == client_order_id),
                None,
            )

        response = self.session.trade_client.order_v3.cancel_order(
            self._resolve_account_id(), client_order_id
        )
        _check_order_throttle(response)
        status = getattr(response, "status_code", None)
        if status != 200:
            if status == 417:
                try:
                    rejection = response.json()
                except ValueError:
                    rejection = None
                if isinstance(rejection, dict) and "ongoing cancellation" in str(rejection.get("message", "")).lower():
                    raise RuntimeError("Webull sandbox order cancellation HTTP 417: ongoing cancellation")
            raise RuntimeError(f"Webull sandbox order cancellation failed with HTTP {status}")
        _check_order_receipt(response, client_order_id)
        if order is not None:
            order.status = OrderStatus.CANCELED
        return order

    def get_buying_power(self) -> Decimal | None:
        """Unleveraged USD buying power: Webull's `buying_power` field when reported, else USD cash.

        The sandbox balance response has no `buying_power` field; it reports `cash_balance` plus
        margin day/overnight multipliers. Margin multipliers and account equity are never used.
        """
        self._require_session()
        response = self.session.trade_client.account_v2.get_account_balance(self._resolve_account_id())
        if getattr(response, "status_code", 200) != 200:
            raise RuntimeError(f"Webull balance request failed; HTTP Status: {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("error_code") or payload.get("success") is False:
            return None
        assets = payload.get("account_currency_assets", [])
        if "account_currency_assets" in payload:
            if not isinstance(assets, list):
                raise ValueError("Invalid Webull currency assets")
            usd = [item for item in assets if isinstance(item, dict) and
                   (item.get("currency") == "USD" or (len(assets) == 1 and "currency" not in item))]
            if len(usd) != 1:
                return None
            payload = usd[0]
        value = _optional_decimal_field(payload, "buying_power", "cash_balance")
        return value if value is not None and value.is_finite() else None

    def _order_details(self, client_order_id: str) -> dict[str, dict[str, Any]]:
        """Read one order detail response, retaining any separately identified sibling legs."""
        self._require_session()
        response = self.session.trade_client.order_v3.get_order_detail(
            self._resolve_account_id(), client_order_id
        )
        _check_order_throttle(response)
        if response.status_code != 200:
            raise RuntimeError(f"Webull order detail failed; HTTP Status: {response.status_code}")
        payload = response.json()
        orders = payload.get("orders") if isinstance(payload, dict) else None
        if not isinstance(orders, list) or payload.get("error_code") or payload.get("success") is False:
            raise RuntimeError("Invalid Webull order detail; reconciliation required")
        details: dict[str, dict[str, Any]] = {}
        for item in orders:
            key = item.get("client_order_id") if isinstance(item, dict) else None
            if not isinstance(key, str) or not key.strip() or key in details:
                raise RuntimeError("Invalid Webull detail ID; reconciliation required")
            details[key] = item
        if details and client_order_id not in details:
            raise RuntimeError("Webull order detail ID mismatch; reconciliation required")
        return details

    def get_order_status(self, client_order_id: str) -> dict[str, Any] | None:
        """Fetch one sandbox order's live status record by client_order_id."""
        return self._order_details(client_order_id).get(client_order_id)

    def sync_orders(self) -> None:
        """Refresh orders and recover missing completed fill prices from history."""
        self._short_snapshot = None
        missing_price: list[PaperOrder] = []
        working: dict[str, dict[str, Any]] = {}
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        if getattr(self, "opening_strategy", False) and len(self.open_orders()) > 1:
            # One batch for working chunks. Disappearance is NOT a fill or a cancellation.
            response = self.session.trade_client.order_v3.get_order_open(self._resolve_account_id(), page_size=100)
            _check_order_throttle(response)
            if response.status_code != 200:
                raise RuntimeError(f"Webull open orders failed; HTTP Status: {response.status_code}")
            records = response.json()
            if not isinstance(records, list):
                raise RuntimeError("Invalid open orders; reconciliation required")
            for row in _open_order_rows(records):
                key = row["client_order_id"]
                if key in working:
                    raise RuntimeError("Invalid or repeated open order ID; reconciliation required")
                working[key] = row
        for order in list(self._orders.values()):
            if not order.client_order_id:
                continue
            if order.status is OrderStatus.OPEN:
                record = (grouped.get((order.combo_id, order.client_order_id)) if order.combo_id else None)
                if record is None:
                    record = working.get(order.client_order_id)
                if not record or not record.get("status") or (
                        order.pending_stop_price is not None and not record.get("stop_price")):
                    if order.combo_id:
                        # The detail endpoint allows only two reads per two seconds.
                        # Reuse a sibling returned by the same detail request in this poll only.
                        details = self._order_details(order.client_order_id)
                        grouped.update({(order.combo_id, key): row for key, row in details.items()})
                        record = details.get(order.client_order_id)
                    else:
                        record = self.get_order_status(order.client_order_id)
                if record is not None:
                    self.apply_order_status(order, record)
                elif order.combo_id or order.order_type is OrderType.STOP:
                    # An earlier SUBMITTED result is not evidence that the leg still works.
                    order.broker_status = None
            if order.status in (OrderStatus.FILLED, OrderStatus.CANCELED) and order.filled_quantity and order.fill_price is None:
                missing_price.append(order)
        if missing_price:
            self._recover_filled_prices_from_history(missing_price)

    def history_records(self, requested_ids: set[str]) -> dict[str, list[dict[str, Any]]] | None:
        """A partial or throttled traversal cannot prove the identity or price of an order."""
        now = monotonic()
        last = getattr(self, "_last_order_history_lookup_at", None)
        if last and now - last < 300:
            return
        self._last_order_history_lookup_at = now
        today = date.today()
        matching: dict[str, list[dict[str, Any]]] = {}

        def collect(value: Any) -> None:
            if isinstance(value, dict):
                client_id = value.get("client_order_id")
                if client_id in requested_ids:
                    matching.setdefault(client_id, []).append(value)
                for child in value.values():
                    collect(child)
            elif isinstance(value, list):
                for child in value:
                    collect(child)

        cursor = {}
        seen = set()
        for _ in range(MAX_OPEN_ORDER_PAGES):
            response = self.session.trade_client.order_v3.get_order_history(
                self._resolve_account_id(), page_size=100,
                start_date=(today - timedelta(days=30)).isoformat(),
                end_date=today.isoformat(), **cursor)
            _check_order_throttle(response)
            if getattr(response, "status_code", 200) != 200:
                return
            history = response.json()
            rows = history
            more = False
            if isinstance(history, dict):
                if history.get("error_code") or history.get("success") is False:
                    return
                rows = history.get("orders", history.get("data"))
                more = history.get("has_more", False)
            if not isinstance(rows, list) or type(more) is not bool:
                return
            collect(rows)
            # A grouped response can contain more than page_size children.
            # Finish every page before accepting even an apparently exact price.
            if not rows:
                if more:
                    return
                break
            if not more and len(rows) < 100 and not any(
                    isinstance(row, dict) and "orders" in row for row in rows):
                break
            try:
                legs = _open_order_rows(rows)
            except RuntimeError:
                return
            if not more and len(legs) < 100:
                break
            key = legs[-1]["client_order_id"]
            if key in seen:
                return
            seen.add(key)
            cursor = {"last_client_order_id": key}
        else:
            return
        return matching

    def _recover_filled_prices_from_history(self, orders: list[PaperOrder]) -> None:
        matching = self.history_records({order.client_order_id for order in orders if order.client_order_id})
        if not matching:
            return
        for order in orders:
            prices = set()
            for record in matching.get(order.client_order_id, []):
                if str(record.get("status", "")).upper() not in (*WEBULL_STATUS_MAP, "PARTIAL_FILLED"):
                    continue
                if not _matches_order(order, record):
                    continue
                try:
                    filled = _decimal_field(record, "filled_quantity", "filled_qty", default=Decimal("-1"))
                    if not filled.is_finite() or filled != order.filled_quantity:
                        continue
                    price = _fill_average(record)
                except InvalidOperation:
                    continue
                if price is not None:
                    prices.add(price)
            # Conflicting duplicates must never assign an arbitrary cost basis.
            if len(prices) == 1:
                order.fill_price = prices.pop()

    def apply_order_status(self, order: PaperOrder, record: dict[str, Any]) -> None:
        status = str(record.get("status", "")).upper()
        mapped = WEBULL_STATUS_MAP.get(status)
        if not _matches_order(order, record):
            kind = "bracket leg" if order.combo_id else "order"
            raise RuntimeError(f"Mismatched Webull {kind}; order reconciliation required")
        total = Decimal(order.quantity)
        if order.combo_id:
            # A partial fill can reduce the paired leg before that leg also
            # executes. A FILLED status then covers only its reported total.
            total = _decimal_field(record, "total_quantity", default=total)
            if not total.is_finite() or total != int(total) or not 0 <= total <= order.quantity:
                raise RuntimeError("Invalid broker bracket quantity; order reconciliation required")
        elif _decimal_field(record, "total_quantity", default=total) != total:
            raise RuntimeError("Mismatched Webull order quantity; order reconciliation required")
        filled = _decimal_field(record, "filled_quantity", "filled_qty",
                                default=total if mapped is OrderStatus.FILLED else Decimal(order.filled_quantity))
        if (not filled.is_finite() or filled != int(filled) or not order.filled_quantity <= filled <= total
                or (mapped is OrderStatus.FILLED and (not filled or filled != total))
                or (status == "PARTIAL_FILLED" and not filled)):
            raise RuntimeError("Invalid broker filled quantity; order reconciliation required")
        # Parse all fields before committing any state. A malformed stop
        # cannot leave a terminal order that future syncs would never reread.
        average = _fill_average(record) if filled else None
        stop = order.stop_price
        if order.order_type is OrderType.STOP and record.get("stop_price") not in (None, ""):
            stop = Decimal(str(record["stop_price"]))
            if not stop.is_finite() or stop <= 0:
                raise RuntimeError("Invalid broker stop price; reconciliation required")
        if filled > order.filled_quantity:
            self._short_snapshot = None
        if average is not None or filled > order.filled_quantity:
            order.fill_price = average
        order.broker_status = status
        order.filled_quantity = int(filled)
        order.stop_price = stop
        if mapped is not None:
            order.status = mapped
        confirmed = order.stop_price is not None and order.pending_stop_price is not None and (
            order.stop_price <= order.pending_stop_price if order.side is OrderSide.BUY
            else order.stop_price >= order.pending_stop_price)
        if order.status is not OrderStatus.OPEN or confirmed:
            order.pending_stop_price = None

    def replace_stop_order(self, order_id: int, stop_price: Decimal) -> PaperOrder:
        """Modify the existing stop, never cancel it to ratchet protection."""
        self._require_session()
        if self.live_mode:
            raise RuntimeError("live order submission is intentionally disabled")
        order = self._orders[order_id]
        if (order.order_type is not OrderType.STOP or order.status is not OrderStatus.OPEN
                or order.stop_triggered or not order.client_order_id or order.stop_price is None):
            raise ValueError("only a tracked working stop can be tightened")
        if not stop_price.is_finite() or stop_price <= 0:
            raise ValueError("a finite positive stop price is required")
        price = _round_to_tick(stop_price)
        if price <= 0:
            raise ValueError("stop price must remain positive after rounding")
        if price > order.stop_price if order.side is OrderSide.BUY else price < order.stop_price:
            raise ValueError("a protective stop cannot be loosened")
        order.pending_stop_price = price
        response = self.session.trade_client.order_v3.replace_order(
            self._resolve_account_id(), [{"client_order_id": order.client_order_id, "stop_price": str(price)}]
        )
        if response.status_code != 200:
            raise RuntimeError(f"Webull stop modification failed; HTTP Status: {response.status_code}")
        _check_order_receipt(response, order.client_order_id)
        record = self.get_order_status(order.client_order_id)
        if record is not None:
            self.apply_order_status(order, record)
        return order

    def restore_tracked_order(self, client_order_id: str, record: dict[str, Any]) -> PaperOrder:
        order = PaperOrder(self._next_order_id, record["symbol"], OrderSide(record["side"]),
                           record["quantity"], OrderType(record.get("order_type", "MARKET")),
                           limit_price=Decimal(record["limit_price"]) if record.get("limit_price") else None,
                           stop_price=Decimal(record["stop_price"]) if record.get("stop_price") else None,
                           trading_session=record.get("trading_session", "CORE"),
                           time_in_force=record.get("time_in_force", "DAY"),
                           pending_stop_price=Decimal(record["pending_stop_price"]) if record.get("pending_stop_price") else None,
                           client_order_id=client_order_id,
                           combo_id=record.get("combo_id"), leg=record.get("leg"))
        self._orders[order.order_id] = order
        self._next_order_id += 1
        return order

    def open_orders(self) -> list[PaperOrder]:
        """Locally tracked orders still open after the latest sync."""
        return [o for o in self._orders.values() if o.status is OrderStatus.OPEN]

    def assert_no_remote_open_orders(self, *, allowed_client_order_ids: frozenset[str] = frozenset()) -> None:
        """Block startup rather than duplicate orders lost from the local cache."""
        self.remote_open_orders(allowed_client_order_ids)

    def remote_open_orders(self, allowed_client_order_ids=None) -> dict[str, dict]:
        """Read every distinct leg. No authority to cancel an unfamiliar broker order."""
        self._require_session()
        account_id = self._resolve_account_id()
        cursor = None
        found = {}
        for _page_index in range(MAX_OPEN_ORDER_PAGES):
            params: dict[str, Any] = {"page_size": 100}
            if cursor is not None:
                params["last_client_order_id"] = cursor
            response = self.session.trade_client.order_v3.get_order_open(account_id, **params)
            _check_order_throttle(response)
            if response.status_code != 200:
                if is_service_unavailable_error(response):
                    raise ServiceUnavailableError("Webull open-order verification returned HTTP 503")
                raise RuntimeError("Cannot verify server-side open orders; startup blocked")
            records = response.json()
            if not isinstance(records, list):
                raise RuntimeError("Unexpected open-order response; startup blocked")
            if not records:
                return found
            for record in _open_order_rows(records):
                client_id = record["client_order_id"]
                if client_id in found:
                    raise RuntimeError("Invalid or repeated open-order page; startup blocked")
                if allowed_client_order_ids is not None and client_id not in allowed_client_order_ids:
                    raise RuntimeError(
                        "Server-side working orders exist; startup blocked to prevent duplicates. "
                        "Resolve existing orders before restarting."
                    )
                found[client_id] = record
            cursor = client_id
        raise RuntimeError("Open-order pagination limit reached; startup blocked")

    def _require_session(self) -> None:
        if self.session is None:
            raise RuntimeError(
                "WebullSandboxBroker requires a configured sandbox session before any order or position calls are made."
            )


def _check_order_receipt(response: Any, client_order_id: str) -> None:
    if callable(getattr(response, "json", None)):
        try:
            receipt = response.json()
        except ValueError:
            raise RuntimeError("Unreadable Webull acknowledgment; reconciliation required") from None
        if isinstance(receipt, dict) and (
            receipt.get("error_code") or receipt.get("success") is False
            or receipt.get("client_order_id") not in (None, client_order_id)
        ):
            raise RuntimeError("Conflicting Webull acknowledgment; reconciliation required")


def _verify_combo_receipt(response: Any, combo: str) -> None:
    receipt = response.json()
    if (not isinstance(receipt, dict) or receipt.get("error_code") or receipt.get("success") is False
            or receipt.get("client_combo_order_id") not in (None, combo)
            or not any(isinstance(receipt.get(k), str) and receipt[k].strip()
                       for k in ("client_combo_order_id", "combo_order_id"))):
        raise RuntimeError("Unverified Webull bracket acknowledgement; reconciliation required")


def _matches_order(order: PaperOrder, record: dict[str, Any]) -> bool:
    """Missing optional fields are allowed. Conflicting identifiers are not."""
    return (not record.get("error_code") and record.get("success") is not False
            and record.get("client_order_id", order.client_order_id) == order.client_order_id
            and (not order.combo_id or record.get("client_combo_order_id") in (None, order.combo_id))
            and str(record.get("symbol", order.symbol)).upper() == order.symbol
            and str(record.get("side", order.side.value)).upper() == order.side.value)


def _fill_average(record: dict[str, Any]) -> Decimal | None:
    value = record.get("filled_avg_price") or record.get("avg_price") or record.get("filled_price")
    if value in (None, ""):
        return None
    price = Decimal(str(value))
    return price if price.is_finite() and price > 0 else None


def _open_order_rows(records: list[Any]) -> list[dict[str, Any]]:
    """Resolve each client ID separately, even when both TP/SL legs share one wrapper.

    Webull can omit the outer client_order_id for a combo. Never use a group's
    status or fills as the status or fills of either child.
    """
    invalid = "Invalid open-order page; startup blocked pending reconciliation"
    rows = []
    for record in records:
        if not isinstance(record, dict):
            raise RuntimeError(invalid)
        outer_id = record.get("client_order_id")
        children = record.get("orders", [record])
        if not isinstance(children, list) or not children:
            raise RuntimeError(invalid)
        child_ids = set()
        for leg in children:
            if not isinstance(leg, dict):
                raise RuntimeError(invalid)
            key = leg.get("client_order_id")
            if key is None and len(children) == 1:
                key = outer_id
                leg = {**leg, "client_order_id": key}
            if not isinstance(key, str) or not key.strip():
                raise RuntimeError(invalid)
            child_ids.add(key)
            rows.append(leg)
        if outer_id is not None and (not isinstance(outer_id, str) or outer_id not in child_ids):
            raise RuntimeError(invalid)
    return rows


def _payload_records(response: Any, *, strict: bool = False) -> list[dict[str, Any]]:
    status = getattr(response, "status_code", None)
    if status is not None and status != 200:
        if is_service_unavailable_error(response):
            raise ServiceUnavailableError("Webull API request failed with HTTP 503")
        raise RuntimeError(f"Webull API request failed with HTTP {status}")
    payload = response.json()
    if isinstance(payload, dict):
        if strict and (payload.get("error_code") or payload.get("success") is False):
            raise RuntimeError("Invalid broker position response; account verification blocked")
        payload = payload.get("data") if strict else payload.get("data", [])
    if not isinstance(payload, list):
        if strict:
            raise RuntimeError("Invalid broker position response; account verification blocked")
        return []
    if strict and any(not isinstance(item, dict) for item in payload):
        raise RuntimeError("Invalid broker position response; account verification blocked")
    return [item for item in payload if isinstance(item, dict)]


class ServiceUnavailableError(RuntimeError):
    status_code = 503


def _retry_hint(headers: Any) -> Any:
    return (headers.get("Retry-After") or headers.get("retry-after")) if hasattr(headers, "get") else None


class OrderRateLimit(RuntimeError):
    """Definite HTTP throttle, including non-JSON responses. Retain no sensitive headers."""

    status_code = 429

    def __init__(self, headers: Any):
        super().__init__("Webull API returned HTTP 429")
        self.retry_after = _retry_hint(headers)


class _PlacementFailure(RuntimeError):
    """Expose only the placement status, reason code, and suggested delay."""

    def __init__(self, response: Any, kind: str):
        self.status_code = getattr(response, "status_code", None)
        self.retry_after = _retry_hint(getattr(response, "headers", None))
        try:
            payload = response.json()
        except (AttributeError, ValueError):
            payload = None
        self.error_code = payload.get("error_code", "") if isinstance(payload, dict) else ""
        message = payload.get("message", "") if isinstance(payload, dict) else ""
        super().__init__(f"Webull sandbox {kind} placement failed with HTTP {self.status_code}; "
                         f"Code: {self.error_code}; Message: {message}")


def _check_placement(response: Any, kind: str) -> None:
    _check_order_throttle(response)
    if getattr(response, "status_code", None) != 200:
        raise _PlacementFailure(response, kind)


def _check_order_throttle(response: Any) -> None:
    if str(getattr(response, "status_code", "")) == "429":
        raise OrderRateLimit(getattr(response, "headers", None))


def is_placement_throttle(error: Exception) -> bool:
    """Never treat an ambiguous transport error as an unprocessed placement."""
    if isinstance(error, (TimeoutError, ConnectionError)):
        return False
    for source in (error, getattr(error, "response", None)):
        status = getattr(source, "http_status", None) or getattr(source, "status_code", None)
        if status is not None:
            return str(status) == "429"
    match = re.search(r"HTTP(?: STATUS)?:?\s*(\d{3})", str(error).upper())
    return match.group(1) == "429" if match else is_rate_limit_error(error)


def is_rate_limit_error(error: Exception) -> bool:
    status = getattr(error, "http_status", None) or getattr(error, "status_code", None)
    if status is not None and str(status) == "429":
        return True
    code = getattr(error, "error_code", getattr(error, "code", ""))
    text = f"{code} {error}".upper()
    return "TOO_MANY_REQUESTS" in text or "HTTP STATUS: 429" in text or "HTTP 429" in text


def is_service_unavailable_error(error: Any) -> bool:
    status = getattr(error, "http_status", getattr(error, "status_code", None))
    if status is not None:
        return str(status) == "503"
    code = getattr(error, "error_code", getattr(error, "code", ""))
    text = f"{code} {error}".upper()
    return "SERVICE_NOT_AVAILABLE" in text or "HTTP STATUS: 503" in text or "HTTP 503" in text


def webull_error_code(error: Exception) -> str:
    code = getattr(error, "error_code", getattr(error, "code", None))
    if code:
        return str(code)[:64]
    text = str(error)
    for marker in ("Code: ", "error_code': '", '"error_code": "'):
        if marker in text:
            value = text.split(marker, 1)[1].split('"', 1)[0].split("'", 1)[0].split(",", 1)[0]
            return value[:64]
    status = getattr(error, "http_status", getattr(error, "status_code", None))
    return f"HTTP_{status}" if status is not None else type(error).__name__


def _optional_decimal_field(record: dict[str, Any], *names: str) -> Decimal | None:
    for name in names:
        value = record.get(name)
        if value not in (None, ""):
            return Decimal(str(value))
    return None


def _decimal_field(
    record: dict[str, Any],
    *names: str,
    default: Decimal | None = None,
) -> Decimal:
    value = _optional_decimal_field(record, *names)
    if value is not None:
        return value
    if default is not None:
        return default
    raise ValueError(f"record is missing a numeric value for {names[0]}")


def _quote_from_snapshot(record: dict[str, Any], *, require_spread: bool = False,
                         overnight_book: bool = False) -> Quote:
    last = _decimal_field(record, "price", "close", "last")
    symbol = str(record.get("symbol") or record.get("ticker") or "").upper()
    if not symbol:
        raise ValueError("snapshot record is missing a symbol")
    if overnight_book:
        try:
            ovn_bid = _optional_decimal_field(record, "ovn_bid")
            ovn_ask = _optional_decimal_field(record, "ovn_ask")
        except ArithmeticError:
            ovn_bid = ovn_ask = None
        if ovn_bid is not None and ovn_ask is not None and ovn_bid.is_finite() and ovn_ask.is_finite() and 0 < ovn_bid <= ovn_ask:
            record = {**record, "bid": record["ovn_bid"], "ask": record["ovn_ask"],
                      "bid_size": record.get("ovn_bid_size"), "ask_size": record.get("ovn_ask_size")}
    overnight_price = Decimal(str(record["ovn_price"])) if record.get("ovn_price") not in (None, "") else None
    overnight_change = Decimal(str(record["ovn_change_ratio"])) * Decimal("100") if record.get("ovn_change_ratio") not in (None, "") else None
    overnight_volume = Decimal(str(record["ovn_volume"])) if record.get("ovn_volume") not in (None, "") else None
    extended_price = _optional_decimal_field(record, "extend_hour_last_price", "ext_price")
    extended_change = _optional_decimal_field(record, "extend_hour_change_ratio", "ext_change_ratio")
    extended_volume = _optional_decimal_field(record, "extend_hour_volume", "ext_volume")
    return Quote(
        symbol=symbol,
        bid=_decimal_field(record, "bid", default=None if require_spread else last),
        ask=_decimal_field(record, "ask", default=None if require_spread else last),
        last=last,
        bid_volume=_optional_decimal_field(record, "bid_size", "bid_volume"),
        ask_volume=_optional_decimal_field(record, "ask_size", "ask_volume"),
        overnight_price=overnight_price,
        overnight_change_ratio=overnight_change,
        overnight_volume=overnight_volume,
        extended_price=extended_price,
        extended_change_ratio=extended_change * 100 if extended_change is not None else None,
        extended_volume=extended_volume,
    )


__all__ = ["BrokerAdapter", "CoverCheckFailed", "OrderPreview", "WebullSandboxBroker", "WebullSdkSession",
           "WebullSessionConfig", "is_rate_limit_error", "webull_error_code"]
