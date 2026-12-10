"""Bounded, non-blocking market context for peak studies. Never submits orders."""

from __future__ import annotations

import logging
import re
import threading
from collections import defaultdict, deque
from datetime import date, datetime, timedelta, timezone
from statistics import correlation, median, pstdev
from typing import Any, Callable, Sequence
from urllib.request import Request, urlopen

from .orderflow import market_time, records
from .paper import Quote
from .patterns import Bar, bars_from_response
from .peak import PeakBar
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


def tape_studies(payload: Any, now: datetime, books: Sequence[Quote] = ()) -> dict[str, Any]:
    ticks: list[tuple[float, bool, float, float]] = []
    rows = records(payload)
    for row in rows:
        stamp = market_time(row.get("time"))
        if stamp is None or not 0 <= (now - stamp).total_seconds() <= 60:
            continue
        size = _number(row.get("volume", 0))
        if size <= 0:
            continue
        side = str(row.get("side", "")).upper()
        if side not in ("BUY", "B", "G", "NB", "SELL", "S", "L", "NS"):
            continue
        ticks.append((stamp.timestamp(), side in ("BUY", "B", "G", "NB"), size, _number(row.get("price") or 0)))
    if not ticks:
        raise ValueError("no fresh classified prints (delayed tape is not live evidence)")
    asof = max(t[0] for t in ticks)
    total = sum(t[2] for t in ticks)
    observed: dict[str, Any] = {"trade_tape": {"asof": asof, "values": [sum(t[2] for t in ticks if t[1]) / total]}}
    if len(ticks) < 10:
        return observed
    sizes = [t[2] for t in ticks]
    block = median(sizes) * 3
    observed["large_prints"] = {"asof": asof, "values": [
        sum(t[1] == buy and t[2] >= block for t in ticks) for buy in (True, False)]}
    levels: dict[float, float] = defaultdict(float)
    for _, _, size, price in ticks:
        if price > 0:
            levels[price] += size
    if len(levels) >= 3:
        ranked = sorted(levels, key=lambda p: levels[p], reverse=True)
        if levels[ranked[0]] > levels[ranked[1]]:
            observed["volume_zone"] = {"asof": asof, "values": [ranked[0]]}
    split = now.timestamp() - 30
    earlier = [t[2] for t in ticks if t[0] < split]
    later = [t[2] for t in ticks if t[0] >= split]
    capped = len(rows) >= 200 and all(
        (stamp := market_time(row.get("time"))) is None or (now - stamp).total_seconds() < 60 for row in rows)
    if not capped and min(len(earlier), len(later)) >= 3:
        observed["tape_activity"] = {"asof": asof, "values": [
            len(later) / len(earlier), (sum(later) / len(later)) / (sum(earlier) / len(earlier))]}
        observed["persistent_tape"] = {"asof": asof, "values": [
            sum(t[2] for t in ticks if t[1] and (t[0] < split) == first) / volume
            for first, volume in ((True, sum(earlier)), (False, sum(later)))]}

    cycles = [0, 0]
    matched_windows = 0
    last_book = 0.0
    for a, b, c in zip(books, books[1:], books[2:]):
        if a.asof is None or b.asof is None or c.asof is None:
            continue
        x, y, z = (stamp.timestamp() for stamp in (a.asof, b.asof, c.asof))
        if not (now.timestamp() - 60 <= x < y < z <= now.timestamp() and z - x <= 15):
            continue
        for i, (prices, depths) in enumerate((
                ((a.bid, b.bid, c.bid), (a.bid_volume, b.bid_volume, c.bid_volume)),
                ((a.ask, b.ask, c.ask), (a.ask_volume, b.ask_volume, c.ask_volume)))):
            if prices[0] != prices[1] or prices[1] != prices[2] or any(d is None or d <= 0 for d in depths):
                continue
            start, dipped, end = [float(d) for d in depths if d is not None]
            consumed = sum(t[2] for t in ticks if x < t[0] <= y and t[1] == bool(i) and t[3] == float(prices[0]))
            if consumed <= 0:
                continue
            matched_windows += 1
            last_book = max(last_book, z)
            cycles[i] += int(dipped <= 0.75 * start and end >= 0.9 * start and consumed >= start - dipped)
    if matched_windows:
        observed["displayed_refill"] = {"asof": min(last_book, asof), "values": cycles}
    return observed


def tape_observation(payload: Any, now: datetime) -> dict[str, Any]:
    return tape_studies(payload, now)["trade_tape"]


def bls_calendar() -> str:
    request = Request("https://www.bls.gov/schedule/news_release/bls.ics",
                      headers={"Accept": "text/calendar", "User-Agent": "god-help-tradebot/0.1"})
    with urlopen(request, timeout=4) as response:
        data = response.read(1_000_001)
    if len(data) > 1_000_000:
        raise ValueError("oversized release calendar")
    return data.decode("utf-8-sig")


def release_times(calendar: str) -> list[float]:
    text = re.sub(r"\r?\n[ \t]", "", calendar.replace("\r\n", "\n"))
    if "BEGIN:VCALENDAR" not in text or "END:VCALENDAR" not in text:
        raise ValueError("invalid release calendar")
    upcoming: set[float] = set()
    for event in re.findall(r"^BEGIN:VEVENT\n(.*?)^END:VEVENT$", text, re.M | re.S):
        if "STATUS:CANCELLED" in event or "RRULE:" in event:
            continue
        start = re.search(r"^DTSTART(?:;TZID=(US-Eastern|US/Eastern|America/New_York))?:(\d{8}T\d{6})(Z?)$", event, re.M)
        if start is None or bool(start[1]) == bool(start[3]):
            continue
        stamp = datetime.strptime(start[2], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc if start[3] else EASTERN)
        upcoming.add(stamp.timestamp())
    if not upcoming:
        raise ValueError("no dated release times")
    return sorted(upcoming)


def market_comparisons(held: dict[int, float], peers: dict[str, dict[int, float]], sector: str | None,
                       now: datetime) -> dict[str, Any]:
    """Compare only contiguous aligned, completed regular-session M1 closes."""
    end = int(now.timestamp() // 60) - 1
    session = get_trading_session(now.date())
    result: dict[str, Any] = {}
    if session is None:
        return result
    opened = int(session.market_open.timestamp() // 60)
    asof = (end + 1) * 60
    for ticker, prices in peers.items():
        length = 21 if ticker == "SPY" else 6
        minutes = range(end - length + 1, end + 1)
        if minutes.start < opened or not all(held.get(m, 0) > 0 and prices.get(m, 0) > 0 for m in minutes):
            continue
        if ticker == sector:
            result["peer_divergence"] = {"asof": asof, "values": [
                (series[end] / series[end - 5] - 1) * 100 for series in (held, prices)]}
        if ticker == "SPY":
            asset, bench = [[series[m] / series[m - 1] - 1 for m in range(end - 19, end + 1)]
                            for series in (held, prices)]
            if min(pstdev(v) for v in (asset[:10], asset[10:], bench[:10], bench[10:])) > 0:
                result["benchmark_regime"] = {"asof": asof, "values": [
                    pstdev(bench[10:]) / pstdev(bench[:10]), correlation(asset[:10], bench[:10]),
                    correlation(asset[10:], bench[10:])]}
    return result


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

    def __init__(self, data_client: Any, logger: logging.Logger | None = None, *,
                 calendar: Callable[[], str] | None = None, review_logger: logging.Logger | None = None) -> None:
        self.client = data_client
        self.logger = logger or logging.getLogger("god_help_tradebot")
        self.review_logger = review_logger
        self._calendar = calendar
        self._releases: list[float] = []
        self._calendar_asof = self._calendar_due = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._due = 0.0
        self._symbol = ""
        self._context: dict[str, Any] = {}
        self._daily: dict[tuple[str, str], tuple[Any, Any]] = {}
        self._daily_retry = 0.0
        self._options: dict[str, tuple[float, dict[str, Any]]] = {}
        self._iv: dict[str, tuple[float, float]] = {}
        self._book_symbol = ""
        self._books: deque[Quote] = deque(maxlen=32)

    def snapshot(self, symbol: str, now: datetime, price: float, *, bars: Sequence[PeakBar] = (),
                 quote: Quote | None = None) -> dict[str, Any]:
        now = now.astimezone(EASTERN)
        with self._lock:
            if symbol != self._book_symbol:
                self._books.clear()
                self._book_symbol = symbol
            if (quote is not None and quote.symbol == symbol and quote.asof is not None and
                    0 <= (now - quote.asof).total_seconds() <= 15 and
                    (not self._books or (self._books[-1].asof is not None and quote.asof > self._books[-1].asof))):
                self._books.append(quote)
            result = clean_context(self._context, now.timestamp()) if symbol == self._symbol else {}
            if not self._stop.is_set() and (self._thread is None or not self._thread.is_alive()) and now.timestamp() >= self._due:
                self._due = now.timestamp() + 60
                self._thread = threading.Thread(target=self._refresh, args=(symbol, now, price, tuple(bars[-24:]),
                                                                          tuple(self._books)), daemon=True,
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
            if self.review_logger is not None:
                self.review_logger.warning("[peak_context_wait] %s: %s unavailable (%s)", symbol, name, type(error).__name__)
            return None

    def _refresh(self, symbol: str, now: datetime, price: float, bars: Sequence[PeakBar] = (),
                 books: Sequence[Quote] = ()) -> None:
        context: dict[str, Any] = {}
        market = self._observe("market/sector", symbol, lambda: self._market(symbol, now))
        if market:
            context.update(market)
        if bars:
            comparisons = self._observe("paired_market_bars", symbol, lambda: self._comparisons(symbol, now, bars))
            if comparisons:
                context.update(comparisons)
        tape = self._observe("trade_tape", symbol, lambda: tape_studies(
            _payload(self.client.market_data.get_tick(symbol, "US_STOCK", count="200", trading_sessions=["RTH"])), now, books))
        if tape:
            context.update(tape)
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
            context.update(self._options[symbol][1])
        calendar = self._calendar
        if calendar is not None:
            clock = now.timestamp()
            if clock >= self._calendar_due:
                dates = self._observe("BLS calendar", symbol, lambda: release_times(calendar()))
                self._calendar_due = clock + (21600 if dates else 3600)
                if dates:
                    self._releases, self._calendar_asof = dates, clock
            upcoming = next((stamp for stamp in self._releases if stamp >= clock), None)
            if upcoming is not None and clock - self._calendar_asof <= 21600:
                context["scheduled_release"] = {"asof": self._calendar_asof, "values": [upcoming]}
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

    def _comparisons(self, symbol: str, now: datetime, bars: Sequence[PeakBar]) -> dict[str, Any]:
        sector = SYMBOL_SECTORS.get(symbol)
        symbols = ["SPY"] + ([sector] if sector and sector != symbol else [])
        end = int(now.replace(second=0, microsecond=0).timestamp() * 1000) - 1
        payload = _payload(self.client.market_data.get_batch_history_bar(
            symbols, "US_ETF", "M1", count=24, real_time_required=True, trading_sessions=["RTH"], end_time=end))
        series = payload.get("result") if is_object(payload) else payload
        if not is_array(series):
            raise ValueError("missing benchmark history")
        peers: dict[str, dict[int, float]] = {}
        for item in series:
            if not is_object(item) or item.get("symbol") not in symbols or item["symbol"] in peers:
                raise ValueError("benchmark history symbol mismatch")
            closes: dict[int, float] = {}
            for bar in bars_from_response([item]):
                minute = int(_bar_time(bar).timestamp() // 60)
                if minute in closes or not finite(bar.close) or bar.close <= 0:
                    raise ValueError("ambiguous benchmark history")
                closes[minute] = bar.close
            peers[item["symbol"]] = closes
        return market_comparisons({b.minute: b.close for b in bars}, peers, sector, now)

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
        iv: dict[str, tuple[float, float]] = {}
        changes: list[tuple[float, float]] = []
        for row in records(payload):
            code = row.get("symbol")
            if code not in symbols or row.get("imp_vol") in (None, ""):
                continue
            stamp = market_time(row.get("quote_time"))
            if stamp is None or not 0 <= (now - stamp).total_seconds() <= 90:
                continue
            try:
                value = _number(row["imp_vol"])
            except (TypeError, ValueError):
                continue  # IV is optional; the same snapshot can still carry valid OI and gamma.
            if value <= 0:
                continue
            iv[code] = (stamp.timestamp(), value)
        for code, (ts, value) in iv.items():
            old = self._iv.get(code)
            if old and 180 <= ts - old[0] <= 600:
                changes.append((ts, value - old[1]))
        self._iv = iv
        result: dict[str, Any] = {}
        if len(changes) >= 3:
            result["iv_change"] = {"asof": min(ts for ts, _ in changes), "values": [median(v for _, v in changes)]}
        concentration = self._observe("gamma_oi", symbol, lambda: options_observation(payload, now, set(symbols)))
        if concentration:
            result["options_positioning"] = concentration
        return result
