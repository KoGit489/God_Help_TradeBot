"""Point-in-time selection books. These events never create extra broker fill ticks."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import replace
from datetime import datetime
from decimal import Decimal

from .execution_evidence import ENTRY_CHAIN_SECONDS, fresh, observed_quote, source_time


class DecisionTrace:
    def __init__(self, raw, when, roster_at=None, spread=Decimal(1), *, allocation=False, final_books=None,
                 allocation_context=None):
        self.gaps = 0
        self.entry = None
        self.books = defaultdict(deque)
        self.spread = spread
        self.alternates = {}
        self.allocation_context = None
        try:
            self._load(raw, when, roster_at, allocation, final_books)
        except (TypeError, ValueError, ArithmeticError, KeyError, AttributeError):
            self.books.clear()
            self.gaps = 1
        if not self.gaps and "ranking_books" in raw and (
                allocation and allocation_context is not None or not allocation and self.entry is not None):
            from . import ranking_books
            try:
                prior = allocation_context if allocation else None
                observed = ranking_books.replay(raw, when, allocation_context=prior)
                if observed and not self.books.keys() & observed.keys():
                    self.allocation_context = ranking_books.next_allocation(raw, raw["ranking_books"], when, prior)
                    self.alternates = observed
            except ranking_books.ERRORS:
                pass  # Missing or invalid alternate evidence can never repair the original decision.
        self.alternate_symbols = frozenset(symbol for _, symbol in self.alternates)

    def _load(self, raw, when, prior, allocation, final_books):
        if type(raw["version"]) is not int or raw["version"] != 1 or not isinstance(raw["stages"], list):
            raise ValueError("unknown decision format")
        last = None
        for step in raw["stages"]:
            stage, symbol = step["stage"], step["symbol"]
            stamp = source_time(step["time"])
            if (stage not in ("rank", "validate", "submit", "allocation")
                    or not isinstance(symbol, str) or not symbol.strip()
                    or not fresh(stamp, when, ENTRY_CHAIN_SECONDS) or prior and stamp < prior):
                raise ValueError("invalid decision sequence")
            row = step["book"]
            quote = None if row is None else observed_quote(row, stamp)
            if row is not None and (row.get("delayed") or not quote or quote.symbol != symbol):
                raise ValueError("unverified decision book")
            self.books[stage, symbol].append((quote, stamp))
            last = (stage, symbol, quote)
            prior = stamp
        chosen = raw["entry"]
        if chosen is not None:
            if (not last or not last[2] or last[:2] != ("submit", chosen["symbol"])
                    or type(chosen["fallback"]) is not bool or chosen["side"] not in ("BUY", "SHORT")
                    or type(chosen["quantity"]) is not int or chosen["quantity"] < 1
                    or not self.books["allocation" if allocation else "validate", chosen["symbol"]]):
                raise ValueError("entry does not match its checks")
            if final_books is not None:
                books = [observed_quote(q, when) for q in final_books if q.get("symbol") == chosen["symbol"]]
                if books != [last[2]]:
                    raise ValueError("paper submission book differs from final observed depth")
            # Older recordings omit this field. A recorded depth assertion must
            # correspond to the executable side at submission, not a ranking book.
            sizing = raw.get("sizing", {})
            if "displayed" in sizing:
                displayed = sizing["displayed"]
                depth = last[2].ask_volume if chosen["side"] == "BUY" else last[2].bid_volume
                if (type(displayed) is not int or displayed != int(depth) or displayed < chosen["quantity"]
                        or type(sizing.get("sent")) is not int or sizing["sent"] != chosen["quantity"]):
                    raise ValueError("sizing differs from submitted order or observed depth")
            self.entry = chosen

    def take(self, stage: str, symbol: str, when: datetime):
        books = self.books.get((stage, symbol))
        if books:
            quote, stamp = books.popleft()
        elif (stage, symbol) in self.alternates:
            quote, stamp = self.alternates.pop((stage, symbol))
        else:
            self.gaps += 1
            return None, when
        if quote and self.spread != 1:
            mid = (quote.bid + quote.ask) / 2
            half = (quote.ask - quote.bid) * self.spread / 2
            quote = replace(quote, bid=max(Decimal("0.0001"), mid-half), ask=mid+half)
        return quote, stamp


def audit_counts():
    return dict(checked=0, matched=0, entries=0, quantity_differences=0, missing=0, gaps=0)


def compare(audit, trace, replayed, *, allocation=False):
    if trace is None:
        audit["missing"] += 1
        return
    audit["gaps"] += trace.gaps
    if allocation:
        return
    expected = trace.entry
    audit["checked"] += 1
    audit["entries"] += int(expected is not None)
    if expected is None:
        audit["matched"] += int(not replayed)
    elif len(replayed) == 1 and all(expected[k] == replayed[0][k] for k in ("symbol", "side", "fallback")):
        audit["matched"] += 1
        audit["quantity_differences"] += int(expected["quantity"] != replayed[0]["quantity"])


def reliable(result, *, baseline=False):
    audit = result.get("decision_audit")
    if not isinstance(audit, dict) or any(type(audit.get(k)) is not int or audit[k] < 0 for k in audit_counts()):
        return False
    return (not audit["missing"] and not audit["gaps"] and audit["checked"] >= audit["entries"]
            and audit["checked"] >= max(audit["matched"], result["trades"])
            and audit["quantity_differences"] <= audit["entries"]
            and (not baseline or (audit["matched"] == audit["checked"] and audit["entries"] >= result["trades"])))
