"""Admission rules shared by offline execution replay, input overlays and audit."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from .config import BotConfig
from .paper import WEBULL_DEPTH_BASIS, Quote
from .schedule import EASTERN, get_trading_session, entry_window_open

Row = dict[str, Any]
ENTRY_CHAIN_SECONDS = 120  # snapshots, confirmation and the execution quote for one entry check


def source_time(value: Any) -> datetime | None:
    try:
        stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
        return stamp if stamp.utcoffset() is not None else None
    except (ValueError, AttributeError, TypeError):
        return None


def fresh(stamp: datetime | None, when: datetime, seconds: int) -> bool:
    return stamp is not None and timedelta(0) <= when.astimezone(timezone.utc) - stamp.astimezone(timezone.utc) <= timedelta(seconds=seconds)


def executable(quote: Quote, when: datetime) -> bool:
    return (quote.reference_price_basis in ("observed_trade", WEBULL_DEPTH_BASIS)
            and fresh(source_time(quote.asof), when, 30)
            and all(v.is_finite() and v > 0 for v in (quote.last, quote.bid, quote.ask))
            and quote.bid <= quote.ask
            and all(v is not None and v.is_finite() and v >= 1 for v in (quote.bid_volume, quote.ask_volume)))


def _known(row: Row, when: datetime) -> bool:
    if any(row.get(key, False) is not False for key in ("synthetic", "inferred")):
        return False
    if "available_at" not in row:
        return True
    asof, available = source_time(row.get("asof")), source_time(row["available_at"])
    return asof is not None and available is not None and asof <= available <= when


def entry_report_known(row: Row, when: datetime, *, max_age_seconds: int | None = None) -> bool:
    stamp = source_time(row.get("asof"))
    return (stamp is not None and stamp <= when and _known(row, when)
            and (max_age_seconds is None or fresh(stamp, when, max_age_seconds)))


def observed_quote(row: Row, when: datetime) -> Quote | None:
    basis = row.get("reference_price_basis", "observed_trade")
    if not _known(row, when):
        return None
    try:
        symbol = row["symbol"]
        if not isinstance(symbol, str) or not symbol.strip():
            return None
        values = [Decimal(str(row.get(key))) for key in ("bid", "ask", "last", "bid_volume", "ask_volume")]
        quote = Quote(symbol, *values, asof=source_time(row.get("asof")), reference_price_basis=basis)
        if basis == WEBULL_DEPTH_BASIS and quote.last != (quote.bid + quote.ask) / 2:
            return None
        return quote if executable(quote, when) else None
    except (KeyError, InvalidOperation):
        return None


def entry_book_symbols(snapshots: list[Row], quotes: list[Row], when: datetime, config: BotConfig) -> set[str]:
    """Coverage only: observed, in-band books satisfying the current spread policy."""
    session = get_trading_session(when.astimezone(EASTERN).date())
    if session is None or not session.market_open <= when < session.exit_time:
        return set()
    if config.timed_trailing_mode and not entry_window_open(when):
        return set()
    candidates = {row["symbol"] for row in snapshots if type(row.get("price")) in (int, float)
                  and config.accepts_price(row["price"])}
    cap = max(config.max_spread_percent, config.fallback_max_spread_percent)
    result = set()
    for row in quotes:
        if row.get("symbol") not in candidates:
            continue
        quote = observed_quote(row, when)
        if (quote is not None and quote.asof is not None and quote.asof >= session.market_open
                and all(config.accepts_price(float(value)) for value in (quote.bid, quote.ask, quote.last))
                and config.accepts_spread((quote.ask - quote.bid) * 200 / (quote.bid + quote.ask), cap)):
            result.add(quote.symbol)
    return result


def observed_borrow(row: Any, when: datetime) -> bool | None:
    if not isinstance(row, dict):
        return None
    record: Row = row
    allowed, source = record.get("shortable"), record.get("source")
    if (type(allowed) is not bool or not isinstance(source, str) or not source.strip()
            or not _known(record, when) or not fresh(source_time(record.get("asof")), when, 86400)):
        return None
    if "expires_at" in record:
        expiry = source_time(record["expires_at"])
        if expiry is None or when >= expiry:
            return None
    return allowed


def align_observations(steps: list[Row]) -> None:
    """Join earlier *available* observations to later discovery polls, never the reverse."""
    books: dict[str, Row] = {}
    borrow: dict[str, Row] = {}
    for step in steps:
        when = datetime.fromisoformat(step["time"])
        for q in step["quotes"]:
            symbol = q["symbol"]
            new_book = observed_quote(q, when)
            if new_book is not None:
                prior = books.get(symbol)
                if (prior and prior != q and source_time(prior["asof"]) == new_book.asof
                        and observed_quote(prior, when) != new_book):
                    raise ValueError(f"conflicting depth at identical source time for {symbol}")
                books[symbol] = q
            elif q.get("asof") is not None:
                books.pop(symbol, None)
        for symbol, row in step["borrow"].items():
            old = borrow.get(symbol)
            if old is not None and observed_borrow(old, when) is not None and observed_borrow(row, when) is not None:
                prior, current = source_time(old["asof"]), source_time(row["asof"])
                assert prior is not None and current is not None
                if current < prior or (current == prior and old["shortable"] != row["shortable"]):
                    raise ValueError(f"ambiguous historical borrow for {symbol} at {when}")
            borrow[symbol] = row
        for symbol in step["shortable"].keys() - step["borrow"].keys():
            borrow.pop(symbol, None)  # a legacy flag isn't evidence of a continuing locate
        by_symbol = {q["symbol"]: index for index, q in enumerate(step["quotes"])}
        for symbol in by_symbol.keys() | {s["symbol"] for s in step["snapshots"]}:
            q = books.get(symbol)
            if q is not None and observed_quote(q, when) is not None:
                index = by_symbol.get(symbol)
                if index is None:
                    step["quotes"].append(q)
                elif step["quotes"][index].get("asof") is None:
                    step["quotes"][index] = q
            if (symbol not in step["borrow"] and symbol in borrow
                    and observed_borrow(borrow[symbol], when) is not None):
                step["borrow"][symbol] = borrow[symbol]
