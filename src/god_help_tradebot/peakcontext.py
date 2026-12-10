"""Bounded, non-blocking market context for peak studies. Never submits orders."""

from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .orderflow import market_time, records
from .patterns import Bar, bars_from_response
from .peakstudies import clean_context, finite, is_array, is_object
from .schedule import EASTERN, get_trading_session

SECTOR_ETFS = ("XLB", "XLC", "XLE", "XLF", "XLI", "XLK", "XLP", "XLRE", "XLU", "XLV", "XLY")
# Explicit mappings only. Unknown companies do not get a guessed sector.
SYMBOL_SECTORS = {
    **{symbol: symbol for symbol in SECTOR_ETFS},
    **{symbol: "SMH" for symbol in ("AVGO", "NVDA", "AMD", "INTC", "QCOM", "MU", "TSM", "ASML", "AMAT", "LRCX")},
    "AAPL": "XLK", "MSFT": "XLK", "AMZN": "XLY", "TSLA": "XLY", "META": "XLC", "GOOG": "XLC", "GOOGL": "XLC",
    "JPM": "XLF", "BAC": "XLF", "XOM": "XLE", "CVX": "XLE",
}


def _number(value: Any) -> float:
    result = float(value)
    if not finite(result):
        raise ValueError("non-finite market data")
    return result


def _payload(response: Any) -> Any:
    if response.status_code != 200:
        raise ValueError(f"HTTP {response.status_code}")
    payload = response.json()
    if is_object(payload) and (payload.get("partial") is True or payload.get("complete") is False):
        raise ValueError("partial market data")
    return payload


def _bar_time(bar: Bar) -> datetime:
    stamp = market_time(bar.time)
    if stamp is None:
        raise ValueError("invalid historical bar time")
    return stamp


def tape_observation(payload: Any, now: datetime) -> dict[str, Any]:
    buy = sell = 0.0
    newest = None
    for row in records(payload):
        stamp = market_time(row.get("time"))
        if stamp is None or not 0 <= (now - stamp).total_seconds() <= 60:
            continue
        size = _number(row.get("volume", 0))
        if size <= 0:
            continue
        side = str(row.get("side", "")).upper()
        if side in ("BUY", "B", "G", "NB"):
            buy += size
        elif side in ("SELL", "S", "L", "NS"):
            sell += size
        else:
            continue
        newest = max(newest, stamp) if newest is not None else stamp
    if newest is None or buy + sell <= 0:
        raise ValueError("no fresh classified prints (delayed tape is not live evidence)")
    return {"asof": newest.timestamp(), "values": [buy / (buy + sell)]}


def options_observation(payload: Any, now: datetime, symbols: set[str]) -> dict[str, Any]:
    weights: dict[float, float] = defaultdict(float)
    stamps: list[datetime] = []
    for row in records(payload):
        if row.get("symbol") not in symbols:
            continue
        stamp = market_time(row.get("quote_time"))
        if stamp is None or not 0 <= (now - stamp).total_seconds() <= 600:
            continue
        strike, interest, gamma = (_number(row.get(key)) for key in ("strike_price", "open_interest", "gamma"))
        if strike <= 0 or interest < 0 or gamma < 0:
            raise ValueError("invalid option observation")
        weights[strike] += interest * gamma
        stamps.append(stamp)
    total = sum(weights.values())
    if len(weights) < 3 or total <= 0:
        raise ValueError("need gamma and OI across at least three strikes")
    strike = max(weights, key=lambda value: (weights[value], -value))
    return {"asof": min(stamps).timestamp(), "values": [strike, weights[strike] / total]}


def seasonality(bars: list[Bar], before: datetime) -> dict[int, list[float]]:
    """Prior-day 15-minute continuation/reversal trials, separate for up and down runs."""
    days: dict[date, dict[int, float]] = defaultdict(dict)
    for bar in bars:
        stamp = market_time(bar.time)
        if stamp is None or stamp.date() >= before.date() or not finite(bar.close) or bar.close <= 0:
            continue
        session = get_trading_session(stamp.date())
        if session is not None and session.market_open <= stamp < session.market_close:
            days[stamp.date()][stamp.hour * 60 + stamp.minute] = bar.close
    counts: dict[int, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
    for day in days.values():
        for minute, price in day.items():
            if minute % 15 or minute - 15 not in day or minute + 15 not in day:
                continue
            prior, after = price - day[minute - 15], day[minute + 15] - price
            if prior == 0:
                continue
            index = 0 if prior > 0 else 1
            counts[minute][index + 2] += 1
            counts[minute][index] += int(prior * after < 0)
    return {minute: [row[0] / row[2], row[1] / row[3], row[2], row[3]]
            for minute, row in counts.items() if min(row[2:]) >= 10}


class PeakContextService:
    """One background request batch per minute, at most one in flight.

    Expensive daily context is cached per held symbol/day; options refresh at most every
    five minutes. Only a local front-expiry/near-money options sample is collected.
    """

    def __init__(self, data_client: Any, logger: logging.Logger | None = None) -> None:
        self.client = data_client
        self.logger = logger or logging.getLogger("god_help_tradebot")
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._due = 0.0
        self._symbol = ""
        self._context: dict[str, Any] = {}
        self._daily: dict[tuple[str, str], tuple[Any, Any]] = {}
        self._daily_retry = 0.0
        self._options: dict[str, tuple[float, dict[str, Any]]] = {}

    def snapshot(self, symbol: str, now: datetime, price: float) -> dict[str, Any]:
        now = now.astimezone(EASTERN)
        with self._lock:
            result = clean_context(self._context, now.timestamp()) if symbol == self._symbol else {}
            if not self._stop.is_set() and (self._thread is None or not self._thread.is_alive()) and now.timestamp() >= self._due:
                self._due = now.timestamp() + 60
                self._thread = threading.Thread(target=self._refresh, args=(symbol, now, price), daemon=True,
                                                name="peak-context")
                self._thread.start()
            return result

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)

    def _observe(self, name: str, symbol: str, fetch: Any) -> Any:
        if self._stop.is_set():
            return None
        try:
            return fetch()
        except Exception as error:
            # SDK error strings can include credentials. Log only a controlled reason or the type.
            self.logger.warning("[peak_context_wait] %s: %s unavailable (%s)", symbol, name, type(error).__name__)
            return None

    def _refresh(self, symbol: str, now: datetime, price: float) -> None:
        context: dict[str, Any] = {}
        market = self._observe("market/sector", symbol, lambda: self._market(symbol, now))
        if market:
            context.update(market)
        tape = self._observe("trade_tape", symbol, lambda: tape_observation(
            _payload(self.client.market_data.get_tick(symbol, "US_STOCK", count="200", trading_sessions=["RTH"])), now))
        if tape:
            context["trade_tape"] = tape
        key = (symbol, now.date().isoformat())
        previous = self._daily.get(key, (None, None))
        if key not in self._daily or (None in previous and now.timestamp() >= self._daily_retry):
            self._daily_retry = now.timestamp() + 3600
            self._daily = {key: (previous[0] or self._observe("prior_levels", symbol, lambda: self._prior(symbol, now)),
                                 previous[1] or self._observe("time_of_day", symbol, lambda: self._history(symbol, now)))}
        prior, history = self._daily[key]
        if prior:
            context["prior_levels"] = prior
        bucket = (now.hour * 60 + now.minute) // 15 * 15
        if history and bucket in history:
            context["time_of_day"] = {"asof": now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp(),
                                      "values": history[bucket]}
        option = self._options.get(symbol)
        if option is None or now.timestamp() - option[0] >= 300:
            row = self._observe("options_positioning", symbol, lambda: self._option_sample(symbol, now, price))
            self._options = {symbol: (now.timestamp(), row or {})}
        if self._options[symbol][1]:
            context["options_positioning"] = self._options[symbol][1]
        with self._lock:
            self._symbol, self._context = symbol, context

    def _market(self, symbol: str, now: datetime) -> dict[str, Any]:
        sector = SYMBOL_SECTORS.get(symbol)
        tickers = list(dict.fromkeys((*SECTOR_ETFS, "SPY", *([sector] if sector else []))))
        payload = _payload(self.client.market_data.get_snapshot(tickers, "US_ETF"))
        moves: dict[str, tuple[float, float]] = {}
        for row in records(payload):
            stamp = market_time(row.get("last_trade_time"))
            if row.get("symbol") not in tickers or stamp is None or not 0 <= (now - stamp).total_seconds() <= 90:
                continue
            price, opened = _number(row.get("price")), _number(row.get("open"))
            if min(price, opened) > 0:
                moves[row["symbol"]] = ((price / opened - 1) * 100, stamp.timestamp())
        result: dict[str, Any] = {}
        if all(ticker in moves for ticker in SECTOR_ETFS):
            result["market_breadth"] = {"asof": min(moves[ticker][1] for ticker in SECTOR_ETFS),
                                       "values": [sum(moves[ticker][0] > 0 for ticker in SECTOR_ETFS) / len(SECTOR_ETFS)]}
        if sector is not None and sector in moves and "SPY" in moves:
            result["sector_strength"] = {"asof": min(moves[sector][1], moves["SPY"][1]),
                                        "values": [moves[sector][0] - moves["SPY"][0]]}
        if not result:
            raise ValueError("fresh sector basket unavailable")
        return result

    def _bars(self, symbol: str, span: str, count: int, end: int) -> list[Bar]:
        payload = _payload(self.client.market_data.get_batch_history_bar(
            [symbol], "US_STOCK", span, count=count, real_time_required=True,
            trading_sessions=["RTH"], end_time=end))
        series = payload.get("result", []) if is_object(payload) else payload
        if not is_array(series) or any(not is_object(row) or row.get("symbol") != symbol for row in series):
            raise ValueError("history symbol mismatch")
        bars = bars_from_response(payload)
        for bar in bars:
            stamp = _bar_time(bar)
            if stamp.timestamp() * 1000 > end or not all(
                    finite(v) and v > 0 for v in (bar.open, bar.high, bar.low, bar.close)):
                raise ValueError("invalid historical bar")
        return bars

    def _prior(self, symbol: str, now: datetime) -> dict[str, Any]:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        bars = self._bars(symbol, "D", 5, int(midnight.timestamp() * 1000) - 1)
        bars = [bar for bar in bars if _bar_time(bar).astimezone(timezone.utc).date() < now.date()]
        if not bars:
            raise ValueError("no completed prior session")
        bar = max(bars, key=_bar_time)
        return {"asof": midnight.timestamp(), "values": [bar.high, bar.low, bar.close]}

    def _history(self, symbol: str, now: datetime) -> dict[int, list[float]]:
        end = int(now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000) - 1
        bars: list[Bar] = []
        for _ in range(2):
            page = self._bars(symbol, "M5", 1200, end)
            if not page:
                break
            bars.extend(page)
            end = int(min(_bar_time(b) for b in page).timestamp() * 1000) - 1
        result = seasonality(bars, now)
        if not result:
            raise ValueError("insufficient prior-day reversal trials (10 per direction)")
        return result

    def _option_sample(self, symbol: str, now: datetime, price: float) -> dict[str, Any]:
        payload = _payload(self.client.instrument.list_option_contracts(
            underlying_symbols=symbol, status="LISTING", strike_price_gte=str(price * 0.95),
            strike_price_lte=str(price * 1.05)))
        candidates: list[tuple[date, float, str]] = []
        for row in records(payload):
            code = row.get("symbol", "")
            match = re.fullmatch(re.escape(symbol) + r"(\d{6})[CP](\d{8})", code)
            if match is None:
                continue
            expiry = datetime.strptime(match[1], "%y%m%d").date()
            strike = int(match[2]) / 1000
            if now.date() <= expiry <= now.date() + timedelta(days=7) and price * 0.95 <= strike <= price * 1.05:
                candidates.append((expiry, abs(strike - price), code))
        if not candidates:
            raise ValueError("no near-expiry standard option contracts in bounded sample")
        front = min(item[0] for item in candidates)
        symbols = [item[2] for item in sorted(candidates) if item[0] == front][:20]
        payload = _payload(self.client.option_market_data.get_option_snapshot(symbols, "US_OPTION"))
        return options_observation(payload, now, set(symbols))
