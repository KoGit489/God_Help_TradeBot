from __future__ import annotations

import math
import calendar
import argparse
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .orderflow import market_time
from .patterns import bars_from_response
from .research import read_json, write_json
from .screen import explosive_score

MAX_COLLECTION_KEYS = 400  # symbol/timespan pairs, so 200 symbols with both daily and 5-minute history
MAX_RETRIES = 4
SEED_RANKED = 20
SEED_RECENT_TRADES = 20
_TICKER_CHARACTERS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-")


def normalize_symbol(symbol: Any) -> str | None:
    """The upper-case ticker, or None when it is not a plain US ticker."""
    ticker = symbol.strip().upper() if isinstance(symbol, str) else ""
    if not ticker or len(ticker) > 20 or not set(ticker) <= _TICKER_CHARACTERS:
        return None
    return ticker


def _history_start(now: datetime, timespan: str) -> int:
    if timespan != "D":
        floor = now.astimezone(timezone.utc) - timedelta(days=180)
    else:
        floor = now.replace(year=now.year - 5, day=min(now.day, calendar.monthrange(now.year - 5, now.month)[1]))
    return int(floor.timestamp() * 1000)


class WebullHistoryCollector:
    def __init__(self, root: str | Path, get_bars: Callable, *, timespan: str = "M5") -> None:
        self.root = Path(root)
        self.get_bars = get_bars
        self.timespan = timespan
        if timespan not in ("M1", "M5", "M15", "M30", "M60", "M120", "M240", "D"):
            raise ValueError("unsupported historical research interval")
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "collection.json"

    def seed(self, symbols: list[str], now: datetime, *, strict: bool = True) -> int:
        """Register symbols for collection; returns how many invalid tickers were skipped.

        Explicit CLI input is strict. The live research path is not: one odd ticker in the
        discovery cache must never stop every other symbol from being collected.
        """
        state = read_json(self.state_path, {"version": 1, "symbols": {}, "offset": 0})
        skipped = 0
        for symbol in symbols:
            ticker = normalize_symbol(symbol)
            if ticker is None:
                if strict:
                    raise ValueError("invalid historical research symbol")
                skipped += 1
                continue
            key = f"{ticker}-{self.timespan}"
            if key not in state["symbols"] and len(state["symbols"]) >= MAX_COLLECTION_KEYS:
                continue
            state["symbols"].setdefault(key, {"symbol": ticker, "timespan": self.timespan,
                                               "end_time": int((now - timedelta(minutes=20)).timestamp() * 1000),
                                               "start_time": _history_start(now, self.timespan),
                                               "status": "pending", "pages": 0, "bars": 0})
        write_json(self.state_path, state)
        return skipped

    def tick(self, now: datetime) -> dict[str, Any]:
        state = read_json(self.state_path, {"version": 1, "symbols": {}, "offset": 0})
        next_attempt = state.get("next_attempt")
        if next_attempt and now < datetime.fromisoformat(next_attempt):
            return {"status": "cooldown", "next_attempt": next_attempt}
        for item in state["symbols"].values():
            # A key that failed repeatedly is parked for a day (it must not starve the others), then retried.
            if item["status"] == "retry_exhausted" and self._parked_for(item, now) >= timedelta(hours=24):
                item.update(status="pending", failures=0)
        pending: list[tuple[str, dict[str, Any]]] = [
            (key, item) for key, item in state["symbols"].items()
            if item["status"] in ("pending", "collecting", "rate_limited", "retry")
        ]
        if not pending:
            return {"status": "idle", "symbols": len(state["symbols"])}
        # Five years of daily bars (about two requests per symbol) are the cheapest, most valuable
        # history, so they finish before the much larger 5-minute backfill starts.
        pool = [pair for pair in pending if pair[1]["timespan"] == "D"] or pending
        index: int = state["offset"] % len(pool)
        key, item = pool[index]
        state["offset"] = index + 1
        state["next_attempt"] = (now + timedelta(seconds=60)).isoformat()
        end_time = item["end_time"]
        if item["timespan"] != "D":
            item["start_time"] = max(item["start_time"], _history_start(now, item["timespan"]))
            if end_time < item["start_time"]:
                item.update(status="retention_limit_reached", checked_at=now.isoformat(),
                            reason="Minute-bar cursor is outside Webull's rolling 180-day window; older requests stopped")
                write_json(self.state_path, state)
                self.report(state, now)
                return {"symbol": item["symbol"], "timespan": item["timespan"], "status": item["status"],
                        "oldest": item.get("oldest"), "bars": item["bars"]}
        if sum(path.stat().st_size for path in (self.root / "bars").glob("**/*.json")) >= 512 * 1024 * 1024:
            item["status"] = "storage_budget_reached"
            write_json(self.state_path, state)
            self.report(state, now)
            return {"status": "storage_budget_reached", "symbol": item["symbol"]}
        try:
            options = {"end_time": end_time}
            if item["timespan"] != "D":
                options.update(trading_sessions=["PRE", "RTH", "ATH", "OVN"])
            response = self.get_bars([item["symbol"]], US_STOCK_CATEGORY, item["timespan"], count=1200,
                                     real_time_required=False, **options)
            status = response.status_code
            if status in (401, 403):
                item["status"] = "permission_blocked"
                item["reason"] = "Webull API permission/subscription required; no subscription purchased"
            elif status == 429:
                item["status"] = "rate_limited"
                state["next_attempt"] = (now + timedelta(minutes=5)).isoformat()
            elif status != 200:
                item["status"] = "retry"
                item["reason"] = f"HTTP {status}"
                state["next_attempt"] = (now + timedelta(minutes=5)).isoformat()
            else:
                self._accept_page(key, item, response.json(), end_time, now)
        except Exception as error:
            status = str(getattr(error, "http_status", getattr(error, "status_code", "")))
            if item["timespan"] != "D" and "end_time cannot be earlier than 180 days ago for minute-level timespan" in str(error).lower():
                item["status"] = "retention_limit_reached"
                item["reason"] = "Webull rejected an older minute-bar cursor at its 180-day retention limit"
            elif status in ("401", "403"):
                item["status"] = "permission_blocked"
                item["reason"] = "Webull API permission/subscription required; no subscription purchased"
            elif status == "417":
                item["status"] = "symbol_or_query_unavailable"
                item["reason"] = "Webull rejected the symbol or historical query; no guessed data used"
            elif is_rate_limit_error(error):
                item["status"] = "rate_limited"
            else:
                item["status"] = "retry"
                item["reason"] = type(error).__name__
            state["next_attempt"] = (now + timedelta(minutes=5)).isoformat()
        if item["status"] == "retry":
            item["failures"] = item.get("failures", 0) + 1
            if item["failures"] >= MAX_RETRIES:
                item["status"] = "retry_exhausted"
                item["reason"] = f"{item.get('reason', 'error')}; parked after {MAX_RETRIES} failed attempts"
        elif item["status"] != "rate_limited":
            item["failures"] = 0
        item["checked_at"] = now.isoformat()
        write_json(self.state_path, state)
        self.report(state, now)
        return {"symbol": item["symbol"], "timespan": item["timespan"], "status": item["status"],
                "oldest": item.get("oldest"), "bars": item["bars"]}

    @staticmethod
    def _parked_for(item: dict[str, Any], now: datetime) -> timedelta:
        try:
            return now - datetime.fromisoformat(item["checked_at"])
        except (KeyError, TypeError, ValueError):
            return timedelta.max

    def _accept_page(self, key: str, item: dict[str, Any], payload: Any, end_time: int, now: datetime) -> None:
        target_status = "five_year_target_reached" if item["timespan"] == "D" else "retention_limit_reached"
        bars = bars_from_response(payload)
        if not bars:
            item["status"] = "exhausted"
            item["reason"] = "API returned no older bars; this is observed availability, not a promised retention limit"
            return
        unique = {}
        skipped = 0
        for bar in bars:
            timestamp = market_time(bar.time)
            if (timestamp is None or any(not math.isfinite(value) or value <= 0 for value in (bar.open, bar.high, bar.low, bar.close))
                    or not math.isfinite(bar.volume) or bar.volume < 0
                    or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
                # One malformed bar is dropped (never repaired); rejecting the page would re-request it forever.
                skipped += 1
                continue
            milliseconds = int(timestamp.timestamp() * 1000)
            if item["start_time"] <= milliseconds <= end_time and timestamp <= now:
                unique[milliseconds] = {"symbol": item["symbol"], "timespan": item["timespan"], "time": timestamp.isoformat(),
                                        "open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close, "volume": bar.volume}
        if skipped:
            item["skipped_bars"] = item.get("skipped_bars", 0) + skipped
        if not unique:
            reached_target = any((timestamp := market_time(bar.time)) is not None and int(timestamp.timestamp() * 1000) < item["start_time"] for bar in bars)
            item["status"] = target_status if reached_target else "no_progress"
            item["reason"] = "No usable bars beyond local target or cursor; pagination stopped safely"
            return
        earliest = min(unique)
        cursor = earliest - 1
        if cursor >= end_time:
            item["status"] = "no_progress"
            return
        page = [unique[stamp] for stamp in sorted(unique)]
        future_low = item.get("future_low_close")
        drawdown = item.get("observed_close_drawdown_percent", 0.0)
        bar_range = item.get("max_bar_range_percent", 0.0)
        for bar in reversed(page):
            close = bar["close"]
            if future_low is not None:
                drawdown = max(drawdown, (close - future_low) / close * 100)
            future_low = min(future_low, close) if future_low is not None else close
            bar_range = max(bar_range, (bar["high"] - bar["low"]) / close * 100)
        directory = self.root / "bars" / key
        path = directory / f"{end_time}.json"
        existed = path.exists()
        write_json(path, {"source": "Webull OpenAPI", "retrieved_at": now.isoformat(), "end_time": end_time, "bars": page,
                          "adjustment": "forward-adjusted" if item["timespan"] == "D" else "unadjusted",
                          "has_historical_bid_ask": False, "has_historical_orderflow": False}, compact=True)
        if not existed:
            item["pages"] += 1
            item["bars"] += len(page)
        item["oldest"] = page[0]["time"]
        item["newest"] = item.get("newest", page[-1]["time"])
        item["end_time"] = cursor
        item["future_low_close"] = future_low
        item["observed_close_drawdown_percent"] = drawdown
        item["max_bar_range_percent"] = bar_range
        item["status"] = target_status if cursor < item["start_time"] else "collecting"

    def report(self, state: dict[str, Any], now: datetime) -> None:
        write_json(self.root / "coverage.json", {
            "source": "Webull OpenAPI", "checked_at": now.isoformat(), "collection": state["symbols"],
            "historical_prices_only": True, "promotion_eligible": False,
            "missing": ["historical bid/ask and depth", "point-in-time confirmations and news", "historical orderflow",
                        "point-in-time delisted universe", "historical short borrow", "verified corporate actions"],
            "warning": "Collected bars are not fabricated executable quotes or full strategy evidence",
        })
        write_json(self.root / "price-context.json", {
            "diagnostic_only": True, "not_strategy_backtest": True, "checked_at": now.isoformat(),
            "series": [{key: item.get(key) for key in ("symbol", "timespan", "oldest", "newest", "bars", "status",
                        "observed_close_drawdown_percent", "max_bar_range_percent")} for item in state["symbols"].values()],
            "limitations": "Current selected-symbol universe; no executable historical bid/ask, fills, or full historical signals",
        })

    def retry_blocked(self) -> None:
        state = read_json(self.state_path, {"version": 1, "symbols": {}, "offset": 0})
        for item in state["symbols"].values():
            if item["status"] in ("permission_blocked", "retry", "retry_exhausted", "no_progress", "symbol_or_query_unavailable"):
                item["status"] = "pending"
                item["failures"] = 0
        state.pop("next_attempt", None)
        write_json(self.state_path, state)


class WebullHistoryResearch:
    def __init__(self, root: Path, get_bars: Callable, data_client: Any = None) -> None:
        self.minute = WebullHistoryCollector(root, get_bars, timespan="M5")
        self.daily = WebullHistoryCollector(root, get_bars, timespan="D")
        self.seeded_at: datetime | None = None
        self.input_collector = None
        if data_client is not None:
            from .historical_inputs import WebullInputCollector
            self.input_collector = WebullInputCollector(root / "inputs", data_client)

    @staticmethod
    def research_symbols(loop: Any) -> list[str]:
        """The most explosive discovered movers (the bot's likely picks), then its recent trades."""
        config = loop.config
        ranked = []
        for snapshot in loop._discovery_cache:
            if not config.accepts_price(snapshot.price) or snapshot.volume < config.min_average_volume:
                continue
            score = max(explosive_score(snapshot, "long"), explosive_score(snapshot, "short"))
            if math.isfinite(score):
                ranked.append((-score, snapshot.symbol))
        ranked.sort()
        symbols = [symbol for _, symbol in ranked[:SEED_RANKED]]
        if loop.performance_store is not None:
            symbols += [trade["symbol"] for trade in loop.performance_store.data["trades"][-SEED_RECENT_TRADES:]]
        # Only plain tickers go on to any collector; an odd symbol is dropped, never an error.
        return list(dict.fromkeys(ticker for ticker in map(normalize_symbol, symbols) if ticker))

    def tick(self, loop: Any) -> dict[str, Any]:
        if loop.exit_plans or loop._pending_limit or loop._pending_exits or loop._rate_limit_backoff_active or loop._consecutive_errors:
            return {"status": "deferred_for_trading"}
        if loop.performance_store is not None and any(loop.performance_store.data[key] for key in ("paused", "active", "orders")):
            return {"status": "deferred_for_reconciliation"}
        now = loop._now()
        if self.seeded_at is None or now - self.seeded_at >= timedelta(minutes=5):
            symbols = self.research_symbols(loop)
            self.minute.seed(symbols, now, strict=False)
            self.daily.seed(symbols, now, strict=False)
            if self.input_collector is not None:
                self.input_collector.seed(symbols)
            self.seeded_at = now
        shared = read_json(self.minute.state_path, {})
        if shared.get("next_attempt") and now < datetime.fromisoformat(shared["next_attempt"]):
            return {"status": "cooldown"}
        slot = shared.get("request_slot", 0) + 1
        shared["request_slot"] = slot
        if self.input_collector is not None and slot % 2 == 0:
            shared["next_attempt"] = (now + timedelta(minutes=1)).isoformat()
            write_json(self.minute.state_path, shared)
            return self.input_collector.tick(now)
        write_json(self.minute.state_path, shared)
        return self.minute.tick(now)


def main() -> None:
    import logging
    from .broker import WebullSandboxBroker

    parser = argparse.ArgumentParser(description="Read-only Webull historical bar collection; no trading or data purchases")
    parser.add_argument("--root", default="research/webull")
    parser.add_argument("--symbols", required=True, help="Comma-separated explicit tickers")
    parser.add_argument("--timespan", choices=("M5", "D"), default="M5")
    parser.add_argument("--requests", type=int, default=1)
    parser.add_argument("--retry-blocked", action="store_true")
    args = parser.parse_args()
    if not 1 <= args.requests <= 5:
        parser.error("request budget must be 1 through 5")
    logging.disable(logging.CRITICAL)
    broker = WebullSandboxBroker.from_env().connect()
    if not broker.sandbox_mode or broker.live_mode:
        raise ValueError("historical collection uses sandbox credentials only")
    collector = WebullHistoryCollector(args.root, broker.session.data_client.market_data.get_batch_history_bar, timespan=args.timespan)
    now = datetime.now(timezone.utc)
    collector.seed(args.symbols.split(","), now)
    if args.retry_blocked:
        collector.retry_blocked()
    for _ in range(args.requests):
        result = collector.tick(datetime.now(timezone.utc))
        print(result)
        if result["status"] in ("cooldown", "idle", "permission_blocked", "rate_limited", "retry", "symbol_or_query_unavailable", "storage_budget_reached"):
            break


if __name__ == "__main__":
    main()