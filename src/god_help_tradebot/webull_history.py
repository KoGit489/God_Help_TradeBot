from __future__ import annotations

import math
import calendar
import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .orderflow import market_time
from .patterns import bars_from_response
from .research import read_json, write_json
from .schedule import EASTERN, get_trading_session, trading_period_day
from .screen import explosive_score
from .selection_signals import BENCHMARKS, history_priorities, m5_bars

MAX_COLLECTION_KEYS = 400  # all symbol/timespan pairs, including M1
MAX_M1_KEYS = 12
BAR_BUDGET = 512 * 1024 * 1024
M1_BUDGET = 64 * 1024 * 1024  # part of, not in addition to, BAR_BUDGET
BASE_BAR_HEADROOM = 8 * 1024 * 1024  # do not give the last shared pages to M1
MAX_RETRIES = 4
SEED_RANKED = 20
SEED_RECENT_TRADES = 20
FORWARD_BAR_BUDGET = 128 * 1024 * 1024
FORWARD_KEEP_DAYS = 45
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
        keys = state["symbols"]
        m1_count = sum(item["timespan"] == "M1" for item in keys.values())
        for symbol in symbols:
            ticker = normalize_symbol(symbol)
            if ticker is None:
                if strict:
                    raise ValueError("invalid historical research symbol")
                skipped += 1
                continue
            key = f"{ticker}-{self.timespan}"
            if key in keys:
                continue
            if self.timespan == "M1":
                if m1_count >= MAX_M1_KEYS:
                    state["m1_admission"] = "m1_key_limit"
                    continue
                if len(keys) >= MAX_COLLECTION_KEYS:
                    # Older deployments reserved no M1 keys. Reuse only a permanently finished
                    # empty slot: never evict a page, active cursor, or retryable permission failure.
                    empty = next((k for k, v in keys.items() if v["timespan"] != "M1"
                                  and v["status"] in ("exhausted", "retention_limit_reached", "five_year_target_reached")
                                  and v["pages"] == v["bars"] == 0 and not (self.root / "bars" / k).exists()), None)
                    if empty is None:
                        state["m1_admission"] = "key_limit_no_safe_empty_slot"
                        continue
                    del keys[empty]
                m1_count += 1
                state["m1_admission"] = "admitted"
            elif len(keys) >= MAX_COLLECTION_KEYS or len(keys) - m1_count >= MAX_COLLECTION_KEYS - MAX_M1_KEYS:
                continue
            end_time = int((now - timedelta(minutes=20)).timestamp() * 1000)
            if self.timespan == "M1":
                latest_daily = market_time(keys.get(f"{ticker}-D", {}).get("newest"))
                if latest_daily is not None:
                    after_daily = (latest_daily + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
                    end_time = min(end_time, int(after_daily.timestamp() * 1000) - 1)
            keys[key] = {"symbol": ticker, "timespan": self.timespan,
                         "end_time": end_time,
                         "start_time": _history_start(now, self.timespan),
                         "status": "pending", "pages": 0, "bars": 0}
        write_json(self.state_path, state)
        return skipped

    def tick(self, now: datetime, *, only_keys: set[str] | None = None) -> dict[str, Any]:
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
            and (only_keys is None or key in only_keys)
        ]
        if not pending:
            return {"status": "idle", "symbols": len(state["symbols"]), "m1_admission": state.get("m1_admission")}
        if any(pair[1]["timespan"] == "M1" for pair in pending):
            groups = {name: [] for name in ("D", "other", "M1")}
            for pair in pending:
                span = pair[1]["timespan"]
                groups[span if span in ("D", "M1") else "other"].append(pair)
            slots = [name for name in ("D", "D", "D", "other", "other", "M1") if groups[name]]
            turn = state.get("bar_turn", 0)
            name = slots[turn % len(slots)]
            state["bar_turn"] = turn + 1
            offsets = state.setdefault("bar_offsets", {})
            index = offsets.get(name, 0)
            pool = groups[name]
            offsets[name] = index + 1
        else:
            pool = [pair for pair in pending if pair[1]["timespan"] == "D"] or pending
            index = state["offset"]
            state["offset"] = index % len(pool) + 1
        key, item = pool[index % len(pool)]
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
        total = m1_bytes = 0
        for path in (self.root / "bars").glob("*/*.json"):
            size = path.stat().st_size
            total += size
            if path.parent.name.endswith("-M1"):
                m1_bytes += size
        remaining = BAR_BUDGET - total
        if item["timespan"] == "M1":
            remaining = min(remaining - BASE_BAR_HEADROOM, M1_BUDGET - m1_bytes)
        if remaining <= 0:
            item["status"] = "storage_budget_reached"
            item["reason"] = ("M1 sub-budget or reserved D/M5 headroom reached" if item["timespan"] == "M1"
                              else "Raw-bar storage budget reached")
            write_json(self.state_path, state)
            self.report(state, now)
            return {"status": "storage_budget_reached", "symbol": item["symbol"]}
        try:
            # With real_time_required=False Webull rounds the M5 request down and
            # omits the candle starting at that boundary. Send the exact boundary
            # while retaining the inclusive millisecond cursor for local filtering.
            options = {"end_time": end_time + int(item["timespan"] == "M5" and end_time % 300_000 == 299_999)}
            if item["timespan"] == "M1":
                options.update(trading_sessions=["RTH"])
            elif item["timespan"] != "D":
                options.update(trading_sessions=["PRE", "RTH", "ATH", "OVN"])
            category = "US_ETF" if item["symbol"] in BENCHMARKS else US_STOCK_CATEGORY
            response = self.get_bars([item["symbol"]], category, item["timespan"], count=1200,
                                     real_time_required=False, **options)
            status = response.status_code
            if status in (401, 403):
                item["status"] = "permission_blocked"
                item["reason"] = "Webull API permission/subscription required; no subscription purchased"
            elif status == 417:
                item["status"] = "symbol_or_query_unavailable"
                item["reason"] = "Webull rejected the symbol or historical query; no guessed data used"
            elif status == 429:
                item["status"] = "rate_limited"
                state["next_attempt"] = (now + timedelta(minutes=5)).isoformat()
            elif status != 200:
                item["status"] = "retry"
                item["reason"] = f"HTTP {status}"
                state["next_attempt"] = (now + timedelta(minutes=5)).isoformat()
            else:
                self._accept_page(key, item, response.json(), end_time, now, remaining)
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

    def _accept_page(self, key: str, item: dict[str, Any], payload: Any, end_time: int, now: datetime, remaining: int,
                     *, forward: bool = False) -> None:
        target_status = "five_year_target_reached" if item["timespan"] == "D" else "retention_limit_reached"
        if item["timespan"] == "M1":
            # This is a single-symbol request. Do not relabel another series, silently
            # invent missing volume, or progress an incomplete provider response.
            series = payload.get("result", payload.get("data")) if isinstance(payload, dict) else payload
            def matches(row: dict) -> bool:
                return (("symbol" not in row or normalize_symbol(row["symbol"]) == item["symbol"])
                        and ("timespan" not in row or str(row["timespan"]).upper() == "M1")
                        and row.get("partial") is not True and row.get("complete") is not False)
            if (not isinstance(series, list) or (isinstance(payload, dict) and not matches(payload))
                    or any(not isinstance(group, dict) or not matches(group)
                           or not isinstance(group.get("result", group.get("data")), list) for group in series)):
                item.update(status="retry", reason="M1 response incomplete or series identity inconsistent")
                return
            rows = [row for group in series for row in group.get("result", group.get("data")) if isinstance(row, dict)]
            if any(not matches(row) for row in rows):
                item.update(status="retry", reason="M1 bar identity inconsistent with requested series")
                return
            if len(rows) > 1200:
                item.update(status="retry", reason="M1 provider page exceeds requested count")
                return
            # bars_from_response normally defaults a blank/invalid volume to zero.
            valid = []
            for row in rows:
                try:
                    if any(isinstance(row[k], bool) or not math.isfinite(float(row[k]))
                           for k in ("open", "high", "low", "close", "volume")):
                        raise ValueError
                except (KeyError, ValueError, TypeError, OverflowError):
                    item["skipped_bars"] = item.get("skipped_bars", 0) + 1
                else:
                    valid.append(row)
            if rows and not valid:
                item.update(status="no_progress", reason="No usable M1 provider rows")
                return
            payload = [{"result": valid}]
        bars = m5_bars(payload, item["symbol"]) if item["timespan"] == "M5" else bars_from_response(payload)
        if not bars:
            item["status"] = "exhausted"
            item["reason"] = "API returned no older bars; this is observed availability, not a promised retention limit"
            return
        unique = {}
        skipped = 0
        for bar in bars:
            timestamp = market_time(bar.time)
            if (timestamp is None or (item["timespan"] == "M1" and (timestamp.second or timestamp.microsecond))
                    or (forward and (timestamp.minute % 5 or timestamp.second or timestamp.microsecond))
                    or any(not math.isfinite(value) or value <= 0 for value in (bar.open, bar.high, bar.low, bar.close))
                    or not math.isfinite(bar.volume) or bar.volume < 0
                    or not bar.low <= min(bar.open, bar.close) <= max(bar.open, bar.close) <= bar.high):
                # One malformed bar is dropped (never repaired); rejecting the page would re-request it forever.
                skipped += 1
                continue
            milliseconds = int(timestamp.timestamp() * 1000)
            if item["start_time"] <= milliseconds <= end_time and timestamp <= now:
                row = {"symbol": item["symbol"], "timespan": item["timespan"], "time": timestamp.isoformat(),
                       "open": bar.open, "high": bar.high, "low": bar.low, "close": bar.close, "volume": bar.volume}
                if item["timespan"] in ("M1", "M5") and milliseconds in unique and row != unique[milliseconds]:
                    item.update(status="retry", reason=f"Conflicting OHLCV at the same {item['timespan']} provider timestamp")
                    return
                unique[milliseconds] = row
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
        directory = self.root / ("forward-bars" if forward else "bars") / key
        path = directory / f"{end_time}.json"
        existed = path.exists()
        payload = {"source": "Webull OpenAPI", "retrieved_at": now.isoformat(), "end_time": end_time, "bars": page,
                   "adjustment": "forward-adjusted" if item["timespan"] == "D" else "unadjusted",
                   "has_historical_bid_ask": False, "has_historical_orderflow": False}
        if item["timespan"] == "M1":
            payload.update(symbol=item["symbol"], timespan="M1", trading_sessions=["RTH"])
        if forward:
            if directory.parent.is_symlink() or directory.is_symlink() or path.is_symlink():
                raise ValueError("invalid forward archive destination")
            payload.update(symbol=item["symbol"], timespan="M5", trading_sessions=["PRE", "RTH"])
        page_size = len(json.dumps(payload, separators=(",", ":"), allow_nan=False).encode()) + len(os.linesep)
        if page_size > remaining + (path.stat().st_size if existed else 0):
            item.update(status="storage_budget_reached", reason="Entire real page would exceed the raw-bar budget")
            return
        write_json(path, payload, compact=True)
        if not existed or forward:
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
            "m1_admission": state.get("m1_admission"), "max_keys": MAX_COLLECTION_KEYS, "max_m1_keys": MAX_M1_KEYS,
            "raw_bar_budget_bytes": BAR_BUDGET, "m1_sub_budget_bytes": M1_BUDGET, "base_bar_headroom_bytes": BASE_BAR_HEADROOM,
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
        self.m1 = WebullHistoryCollector(root, get_bars, timespan="M1")
        self.seeded_at: datetime | None = None
        self.forward_state = self.minute.root / "forward.json"
        self._remembered: tuple[Any, ...] | None = None
        self.input_collector = None
        if data_client is not None:
            from .historical_inputs import WebullInputCollector
            self.input_collector = WebullInputCollector(root / "inputs", data_client)

    @staticmethod
    def research_symbols(loop: Any) -> list[str]:
        """Seed both selection tiers, other strong movers, and recent trades within the existing budget."""
        config = loop.config
        ranked = []
        for snapshot in loop._discovery_cache:
            if not config.accepts_price(snapshot.price) or snapshot.volume < config.min_average_volume:
                continue
            score = max(explosive_score(snapshot, "long"), explosive_score(snapshot, "short"))
            if math.isfinite(score):
                ranked.append((-score, snapshot.symbol))
        ranked.sort()
        priority = []
        if config.timed_trailing_mode:
            longs, shorts, weak = history_priorities(loop._discovery_cache, config)
            for i in range(SEED_RANKED):
                priority.extend(longs[i:i+1] + shorts[i:i+1])
                if i < 3:
                    priority.extend(weak[i:i+1])
        symbols = list(dict.fromkeys(priority + [symbol for _, symbol in ranked]))[:SEED_RANKED]
        if loop.performance_store is not None:
            symbols += [trade["symbol"] for trade in loop.performance_store.data["trades"][-SEED_RECENT_TRADES:]]
        # Only plain tickers go on to any collector; an odd symbol is dropped, never an error.
        return list(dict.fromkeys(ticker for ticker in map(normalize_symbol, symbols) if ticker))

    def _remember_roster(self, loop: Any, now: datetime) -> None:
        """Checkpoint the latest pre-open shortlist locally. Market data calls are deferred until after close."""
        window = getattr(loop, "_discovery_window", None)
        if not window or window[0] != now.date() or not loop._discovery_cache:
            return
        scan = (window, getattr(loop, "_discovery_at", None))
        if scan == self._remembered:
            return
        session = get_trading_session(now.date())
        if session is None or not session.market_open - timedelta(minutes=loop.config.scan_lead_minutes) <= now < session.market_open:
            return
        symbols = self.research_symbols(loop)
        write_json(self.forward_state, {"day": now.date().isoformat(), "observed_at": now.isoformat(),
                                        "shortlist": symbols[:SEED_RANKED]})
        self._remembered = scan

    def _forward_space(self, close: datetime) -> int:
        """Bound only this collector's rolling pages. Never evict the historical archive."""
        directory = self.minute.root / "forward-bars"
        if directory.is_symlink():
            raise ValueError("invalid forward archive directory")
        cutoff = int((close - timedelta(days=FORWARD_KEEP_DAYS)).timestamp() * 1000)
        pages = sorted((int(p.stem), p) for p in directory.glob("*-M5/*.json")
                       if len(p.stem) == 13 and p.stem.isascii() and p.stem.isdigit()
                       and p.is_file() and not p.is_symlink() and not p.parent.is_symlink())
        available = FORWARD_BAR_BUDGET - sum(p.stat().st_size for _, p in pages)
        for stamp, path in pages:
            if stamp >= cutoff and available >= 512 * 1024:
                break
            available += path.stat().st_size
            path.unlink()
            if not any(path.parent.iterdir()):
                path.parent.rmdir()
        return available

    def _forward_tick(self, loop: Any, now: datetime, shared: dict[str, Any]) -> dict[str, Any] | None:
        """Fetch one current, unadjusted M5 page per selected symbol after the regular session.

        The legacy cursor only travels backwards and its archive may be full. This separate queue
        shares the same request cooldown and takes no slots from opening execution.
        """
        day = trading_period_day(now)
        session = get_trading_session(day)
        if session is None or now < session.market_close + timedelta(minutes=20):
            return None
        state = read_json(self.forward_state, {})
        if state.get("day") != day.isoformat():
            state = {"day": day.isoformat(), "shortlist": []}
        if "symbols" not in state:
            # The saved roster survives a midday service restart. Include the actual fill
            # first, even if a later opening scan changed the premarket selection.
            trades = loop.performance_store.data["trades"] if loop.performance_store is not None else []
            traded = [t["symbol"] for t in trades[-SEED_RECENT_TRADES:]
                      if (opened := market_time(t.get("opened_at"))) is not None and opened.date() == day]
            window = getattr(loop, "_discovery_window", None)
            last = self.research_symbols(loop) if window and window[0] == day else []
            earlier = state["shortlist"]
            symbols = traded + earlier[:9] + last[:9] + earlier[9:] + last[9:]
            state["symbols"] = list(dict.fromkeys(s for s in map(normalize_symbol, symbols) if s))[:SEED_RANKED]
            state["outcomes"] = {}
            state["promotion_eligible"] = False
            write_json(self.forward_state, state)
        symbol = next((s for s in state["symbols"] if s not in state["outcomes"]), None)
        if not symbol:
            return None
        if normalize_symbol(symbol) != symbol:
            raise ValueError("invalid forward collector ticker")
        end_time = int(session.market_close.timestamp() * 1000) - 1
        item = {"symbol": symbol, "timespan": "M5", "pages": 0, "bars": 0,
                "start_time": int((session.market_close - timedelta(days=21)).timestamp() * 1000)}
        shared["next_attempt"] = (now + timedelta(minutes=1)).isoformat()
        write_json(self.minute.state_path, shared)
        try:
            response = self.minute.get_bars([symbol], "US_ETF" if symbol in BENCHMARKS else US_STOCK_CATEGORY,
                                            "M5", count=1200, real_time_required=False,
                                            trading_sessions=["PRE", "RTH"], end_time=end_time + 1)
            if response.status_code != 200:
                raise RuntimeError(f"HTTP Status: {response.status_code}")
            self.minute._accept_page(f"{symbol}-M5", item, response.json(), end_time, now,
                                     self._forward_space(session.market_close), forward=True)
            if item["bars"]:
                item["status"] = ("recorded" if market_time(item["newest"]).date() == day else "older_bars_only")
        except Exception as error:
            item.update(status="rate_limited" if is_rate_limit_error(error) else "unavailable", reason=type(error).__name__)
            shared["next_attempt"] = (now + timedelta(minutes=5)).isoformat()
            write_json(self.minute.state_path, shared)
        state["outcomes"][symbol] = {k: item[k] for k in ("status", "bars", "oldest", "newest", "reason") if k in item}
        write_json(self.forward_state, state)
        return {"source": "forward-bars", "symbol": symbol, "day": state["day"], **state["outcomes"][symbol]}

    def tick(self, loop: Any) -> dict[str, Any]:
        if loop.exit_plans or loop._pending_limit or loop._pending_exits or loop._rate_limit_backoff_active or loop._consecutive_errors:
            return {"status": "deferred_for_trading"}
        if loop.performance_store is not None and any(loop.performance_store.data[key] for key in ("paused", "active", "orders")):
            return {"status": "deferred_for_reconciliation"}
        now = loop._now()
        if loop.config.timed_trailing_mode:
            self._remember_roster(loop, now.astimezone(EASTERN))
        if self.seeded_at is None or now - self.seeded_at >= timedelta(minutes=5):
            symbols = self.research_symbols(loop)
            self.minute.seed(list(BENCHMARKS), now, strict=False)
            known = read_json(self.daily.state_path, {"symbols": {}})["symbols"]
            slots = MAX_COLLECTION_KEYS - MAX_M1_KEYS - sum(v["timespan"] != "M1" for v in known.values())
            paired = []
            for symbol in symbols:
                cost = sum(f"{symbol}-{span}" not in known for span in ("D", "M5"))
                if cost <= slots:
                    paired.append(symbol)
                    slots -= cost
            self.minute.seed(paired, now, strict=False)
            self.daily.seed(paired, now, strict=False)
            # Also bootstrap from an existing daily archive when the market is closed and
            # discovery is empty. A symbol without daily rows cannot enter the lab's roster.
            daily = [v["symbol"] for v in known.values() if v["timespan"] == "D" and v["bars"]
                     and (latest := market_time(v.get("newest"))) is not None
                     and latest.timestamp() * 1000 >= _history_start(now, "M1")]
            self.m1.seed(list(dict.fromkeys([s for s in symbols if s in daily] + daily)), now, strict=False)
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
        if loop.config.timed_trailing_mode:
            result = self._forward_tick(loop, now.astimezone(EASTERN), shared)
            if result is not None:
                return result
            from .history_backfill import track_roster
            result = track_roster(self.minute.root, now, self.minute.get_bars)
            # Alternate spare slots with the regular collector. No historical
            # repair is allowed to interrupt trading or fixed-roster tracking.
            if (result is None and slot % 4 == 3 and getattr(loop.config, "paper_mode", False) is True
                    and not getattr(getattr(loop, "broker", None), "live_mode", False)):
                try:
                    from .history_recovery import tick
                    result = tick(self.minute.root, now, self.minute.get_bars)
                except Exception as error:
                    result = {"source": "history_recovery", "status": "retry",
                              "reason": type(error).__name__, "promotion_eligible": False}
            if result is not None:
                pause = 5 if result["status"] in ("rate_limited", "retry") else 1
                shared["next_attempt"] = (now + timedelta(minutes=pause)).isoformat()
                write_json(self.minute.state_path, shared)
                return result
        write_json(self.minute.state_path, shared)
        return self.minute.tick(now)


def main() -> None:
    import logging
    from .broker import WebullSandboxBroker

    parser = argparse.ArgumentParser(description="Read-only Webull historical bar collection; no trading or data purchases")
    parser.add_argument("--root", default="research/webull")
    parser.add_argument("--symbols", required=True, help="Comma-separated explicit tickers")
    parser.add_argument("--timespan", choices=("M1", "M5", "D"), default="M5")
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
        result = collector.tick(datetime.now(timezone.utc), only_keys={f"{s.strip().upper()}-{args.timespan}"
                                                                      for s in args.symbols.split(",")})
        print(result)
        if result["status"] in ("cooldown", "idle", "permission_blocked", "rate_limited", "retry", "symbol_or_query_unavailable", "storage_budget_reached"):
            break


if __name__ == "__main__":
    main()
