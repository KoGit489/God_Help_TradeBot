"""Dated paper instrument evidence, independent of requests to trade or individual fills."""

from __future__ import annotations

from collections import Counter
from datetime import date, datetime, timedelta
import json
import logging
from threading import Event, Lock, Thread
from time import monotonic

from .broker import US_STOCK_CATEGORY, is_rate_limit_error
from .execution_evidence import fresh, source_time
from .historical_inputs import valid_symbol
from .schedule import EASTERN, get_trading_session

SOURCE = "webull_sandbox_stock_profile"
AGE = timedelta(seconds=60)
LOG = logging.getLogger("god_help_tradebot")


def profiles(response, requested, received):
    """Retain explicit, unambiguous stock properties. Availability starts at receipt."""
    if response.status_code != 200:
        raise RuntimeError(f"HTTP {response.status_code}")
    rows = response.json()
    if isinstance(rows, dict):
        if rows.get("partial") or rows.get("complete") is False or rows.get("error_code"):
            return {}
        rows = rows.get("data")
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        return {}
    symbols = Counter(str(r.get("symbol")).upper() for r in rows)
    result = {}
    for row in rows:
        symbol = str(row.get("symbol")).upper()
        if (symbol not in requested or symbols[symbol] != 1
                or row.get("category", US_STOCK_CATEGORY) != US_STOCK_CATEGORY
                or any(row.get(k, False) is not False for k in ("synthetic", "inferred", "delayed"))
                or row.get("delay_minutes", 0) != 0):
            continue
        status = row.get("status")
        shortable, easy = row.get("shortable"), row.get("easy_to_borrow")
        if (type(shortable) is not bool or status not in ("OC", "CO", "NT")
                or easy is not None and type(easy) is not bool):
            continue
        stamp = source_time(row.get("asof", received))
        known = source_time(row.get("available_at", received))
        expiry = source_time(row.get("expires_at", received + AGE))
        if (not fresh(stamp, received, AGE.total_seconds()) or not known or not stamp <= known <= received
                or not expiry or min(expiry, stamp + AGE) <= received):
            continue
        result[symbol] = dict(symbol=symbol, shortable=shortable, easy_to_borrow=easy, status=status,
                              source=SOURCE, asof=stamp.isoformat(), available_at=received.isoformat(),
                              expires_at=min(expiry, stamp + AGE).isoformat())
    return result


def availability(row, symbol, when):
    """Profile 'shortable' alone is weaker than explicit easy-to-borrow evidence."""
    if (not isinstance(row, dict) or row.get("symbol") != symbol or row.get("source") != SOURCE
            or type(row.get("shortable")) is not bool or row.get("status") not in ("OC", "CO", "NT")
            or any(row.get(k, False) is not False for k in ("delayed", "inferred", "synthetic"))):
        return "unknown"
    stamp, received, expires = (source_time(row.get(k)) for k in ("asof", "available_at", "expires_at"))
    if (not stamp or not received or not expires or not stamp <= received <= when < expires <= stamp + AGE):
        return "unknown"
    if not row["shortable"] or row["status"] != "OC":
        return "unavailable"
    if row.get("easy_to_borrow") is True:
        return "easy_to_borrow"
    return "not_easy_to_borrow" if row.get("easy_to_borrow") is False else "shortable_only"


class ProfileReader:
    """Bounded, non-blocking market-data cache. No account client, entry veto or order path."""

    def __init__(self, config, session, stop):
        self.config, self.session, self.stop = config, session, stop
        self.ready, self.lock = Event(), Lock()
        self.pending, self.cache = {}, {}
        self.thread = None

    def offer(self, when, symbols):
        if (self.stop.is_set() or not self.config.api_key or not self.config.api_secret
                or not self.session.market_open - AGE <= when < self.session.exit_time):
            return
        with self.lock:
            for sym in symbols:
                if not (isinstance(sym, str) and 1 <= len(sym) <= 20 and valid_symbol(sym)):
                    continue
                if availability(self.cache.get(sym), sym, when + timedelta(seconds=20)) == "unknown":
                    self.pending.setdefault(sym, when)
                if len(self.pending) >= 500:
                    break
            if self.pending:
                self.ready.set()
                if not self.thread or not self.thread.is_alive():
                    self.thread = Thread(target=self._run, daemon=True, name="shadow-instruments")
                    self.thread.start()

    def latest(self, when, symbols):
        with self.lock:
            return {s: self.cache[s].copy() for s in symbols
                    if availability(self.cache.get(s), s, when) != "unknown"}

    def _run(self):
        from .shadow_capture import _market_only, _quiet_sdk

        client = None
        while not self.stop.is_set() and datetime.now(EASTERN) < self.session.exit_time:
            if not self.ready.wait(1):
                continue
            now = datetime.now(EASTERN)
            with self.lock:
                self.pending = {s: t for s, t in self.pending.items() if fresh(t, now, 60)}
                names = list(self.pending)[:100]
                for name in names:
                    del self.pending[name]
                if not self.pending:
                    self.ready.clear()
            if not names:
                continue
            try:
                start = monotonic()
                with _quiet_sdk():
                    if client is None:
                        client = _market_only(self.config).session.data_client.instrument
                    lookup = getattr(client, "list_instruments", None) or client.get_instrument
                    response = lookup(",".join(names), US_STOCK_CATEGORY)
                received = datetime.now(EASTERN)
                facts = profiles(response, names, received) if monotonic() - start < 30 else {}
                with self.lock:
                    self.cache = {s: row for s, row in self.cache.items()
                                  if s not in names and availability(row, s, received) != "unknown"}
                    self.cache.update(facts)
                LOG.info("[short_evidence] requested=%s dated_profiles=%s easy_to_borrow=%s",
                         len(names), len(facts), sum(availability(r, s, received) == "easy_to_borrow"
                                                     for s, r in facts.items()))
                wait = 4  # below the 30/minute sandbox profile limit
            except Exception as error:
                LOG.warning("[shadow_gap] short profiles unavailable (%s)", type(error).__name__)
                wait = 300 if is_rate_limit_error(error) else 60
            self.stop.wait(wait)


def summary(rows):
    """Counts are candidates, not independent trades or borrow reservations."""
    shorts = [r for r in rows if r.get("side") == "short"]
    status = Counter(r.get("instrument_status", "unknown") for r in shorts)
    return dict(hypothetical_candidates=len(shorts), instrument_status=dict(status),
                shortable_profiles=sum(status[k] for k in ("easy_to_borrow", "shortable_only", "not_easy_to_borrow")),
                with_borrow_evidence=sum(r.get("borrow") == "confirmed" for r in shorts),
                denied=sum(r.get("borrow") == "denied" for r in shorts),
                unknown=sum(r.get("borrow") == "unknown" for r in shorts))


def report(root, data, now, recorded):
    """Count only request-matched cumulative fills already validated by the compactor."""
    result = dict(promotion_eligible=False, opening=summary(r for r in recorded if r.get("cohort") == "forward"),
                  method="Instrument flags at decision time are distinct from a locate or a fill. "
                         "Actuals count priced paper short orders from both tiers in the completed recording index. "
                         "Chunks may share a session. Unindexed or changed tapes need the next refresh.")
    try:
        index = root / "recorded" / "index.json"
        if not index.is_file():
            return dict(result, actuals_status="waiting_for_index")
        entries = json.loads(index.read_text(encoding="utf-8"))["days"]
        orders, days, shares, unmatched = 0, 0, 0, 0
        for name, item in entries.items():
            day = date.fromisoformat(name)
            session = get_trading_session(day)
            if not session or now < session.market_close:
                continue
            path = data / f"{day}.jsonl"
            if not path.is_file() or path.is_symlink() or (item.get("raw_size"), item.get("raw_mtime_ns")) != (
                    path.stat().st_size, path.stat().st_mtime_ns):
                unmatched += 1
                continue
            fills = item.get("short_fills", {})
            days += bool(fills)
            for fill in fills.values():
                orders += 1
                shares += fill["quantity"]
        return dict(result, actuals_status="indexed", actual_short_sessions=days, actual_short_orders=orders,
                    actual_short_shares=shares, excluded_index_days=unmatched)
    except (OSError, ValueError, AttributeError, KeyError, TypeError):
        return dict(result, actuals_status="unavailable")
