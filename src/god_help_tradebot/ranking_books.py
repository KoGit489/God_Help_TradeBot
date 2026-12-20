"""Observe independent execution checks for two ranked alternatives.

Only the original paper entry supplies the checkpoint times. The observer
never requests a quote and never fabricates a fill or a locate. Raw streaming
depth is copied before sampling into the primary recorder. The diagnostic
comparison archive and its hypothetical outcomes are not inputs.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from .execution_evidence import ENTRY_CHAIN_SECONDS, fresh, observed_quote, source_time
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session

RULES = "contemporaneous-ranking-depth-v1"
STREAM = "webull_sandbox_stream"
PHASES = ("validate", "submit")
ERRORS = (KeyError, ValueError, ArithmeticError, TypeError, AttributeError, IndexError)


def _clean(row):
    return (isinstance(row, dict) and row.get("promotion_eligible", True) is True
            and not row.get("delay_minutes", 0)
            and all(row.get(k, False) is False for k in ("delayed", "synthetic", "inferred")))


def nominees(raw):
    """Use the same bounded, pre-outcome order for the watch and for the checkpoints."""
    from .historical_inputs import valid_symbol
    chosen = raw["entry"]["symbol"]
    contenders = raw["contenders"]
    if not isinstance(contenders, list) or len(contenders) > 6:
        return {}
    ranked, sides = [], {}
    for row in contenders:
        symbol = row["symbol"]
        if (not _clean(row) or type(row["rank"]) is not int or row["rank"] <= 0
                or row["side"] not in ("long", "short") or not valid_symbol(symbol) or len(symbol) > 20):
            return {}
        if symbol != chosen and row["status"] in ("viable", "not_examined", "confirmation_pending"):
            ranked.append((row["status"] != "viable", row["rank"], symbol, row["side"]))
    for _, _, symbol, side in sorted(ranked):
        sides.setdefault(symbol, side)
        if len(sides) == 2:
            break
    return sides


def _plan(raw, when, session):
    """Bind each alternative to real rank depth or a prepared opening recheck."""
    choice = raw["entry"]
    fallback = choice["fallback"]
    if (not session or not _clean(raw) or not _clean(choice) or type(fallback) is not bool
            or raw["tier"] != ("fallback" if fallback else "main")
            or not session.market_open <= when < session.exit_time
            or (fallback and when < session.market_open + timedelta(minutes=15))
            or (not fallback and when >= session.market_open + OPENING_WINDOW)):
        return {}
    stages = raw["stages"]
    if len(stages) < 2 or len(stages) > 128:
        return {}
    checkpoints = []
    for phase, stage in zip(PHASES, stages[-2:]):
        stamp = source_time(stage["time"])
        if (stage["symbol"] != choice["symbol"] or stage["stage"] != phase or not _clean(stage)
                or not _clean(stage["book"]) or not fresh(stamp, when, ENTRY_CHAIN_SECONDS)
                or stamp < session.market_open or not observed_quote(stage["book"], stamp)):
            return {}
        checkpoints.append(stamp)
    if checkpoints[0] >= checkpoints[1] or any(r["stage"] != "rank" for r in stages[:-2]):
        return {}
    prepared = len(stages) == 2 and not fallback
    result = {}
    for symbol, side in nominees(raw).items():
        if prepared:
            result[symbol] = (side, session.market_open - timedelta(microseconds=1), checkpoints)
            continue
        ranks = [r for r in stages[:-2] if r["symbol"] == symbol]
        if len(ranks) != 1 or not _clean(ranks[0]) or not _clean(ranks[0]["book"]):
            continue
        at = source_time(ranks[0]["time"])
        if at and session.market_open <= at < checkpoints[0]:
            rank = observed_quote(ranks[0]["book"], at)
            if rank and rank.symbol == symbol and rank.asof >= session.market_open:
                result[symbol] = (side, at, checkpoints)
    return result


@dataclass(frozen=True)
class _Allocation:
    """Only alternatives observed on the original paper submission may follow its chunks."""
    selected: str
    side: str
    fallback: bool
    started: datetime
    previous: datetime
    nominees: tuple[tuple[str, str], ...]

    def eligible(self, when, symbol):
        return (symbol == self.selected and self.previous < when
                and self.started.astimezone(EASTERN).date() == when.astimezone(EASTERN).date())


def next_allocation(raw, captured, when, prior=None):
    """Advance from validated or freshly captured observations only, never an invented order."""
    if not captured:
        return None
    # The final book can predate the submission. A subsequent chunk may
    # consume only observations newer than the end of the previous check.
    names = tuple((s, item["side"]) for s, item in captured["alternatives"].items())
    if prior:
        return _Allocation(prior.selected, prior.side, prior.fallback, prior.started, when, names)
    entry = raw["entry"]
    stamp = source_time(raw["stages"][-1]["time"])
    return _Allocation(entry["symbol"], entry["side"], entry["fallback"], stamp, when, names)


def _allocation_plan(raw, when, session, prior):
    """Use real allocation checkpoints. A budget-only check supplies no submission book."""
    stages, entry = raw["stages"], raw["entry"]
    if (not prior or not session or not _clean(raw) or raw["tier"] != "allocation"
            or not session.market_open <= prior.started < when < session.exit_time
            or not isinstance(stages, list) or len(stages) != (1 if entry is None else 2)):
        return {}
    if entry is not None and (not _clean(entry) or entry["symbol"] != prior.selected
                              or entry["side"] != prior.side or entry["fallback"] is not prior.fallback):
        return {}
    previous, checkpoints = prior.previous, []
    for phase, stage in zip(("allocation", "submit"), stages):
        stamp = source_time(stage["time"])
        if (not _clean(stage) or stage["stage"] != phase or stage["symbol"] != prior.selected
                or not fresh(stamp, when, ENTRY_CHAIN_SECONDS) or stamp <= previous
                or not _clean(stage["book"]) or stage["book"]["symbol"] != prior.selected
                or not observed_quote(stage["book"], stamp)):
            return {}
        checkpoints.append(stamp)
        previous = stamp
    return {symbol: (side, prior.previous, checkpoints) for symbol, side in prior.nominees}


def _plans(raw, when, session, prior):
    if prior is None:
        return PHASES, _plan(raw, when, session)
    phases = ("allocation", "submit") if raw["entry"] else ("allocation",)
    return phases, _allocation_plan(raw, when, session, prior)


def capture(raw, when, tape, *, allocation_context=None):
    """Read at most two bounded buffers. Contention leaves the optional path unknown."""
    if tape is None:
        return None
    phases, plans = _plans(raw, when, tape.session, allocation_context)
    if not plans or not tape.lock.acquire(blocking=False):
        return None
    try:
        histories = {key: list(tape.recent.get(key, ())) for key in plans}
    finally:
        tape.lock.release()
    selected = {}
    for symbol, (side, previous, checkpoints) in plans.items():
        books = []
        for phase, at in zip(phases, checkpoints):
            available = [(stamp, received, book) for stamp, received, source, book in histories[symbol]
                         if source == STREAM and previous < stamp <= received <= at
                         and fresh(stamp, at, 30)]
            if not available:
                break
            stamp, received, book = max(available, key=lambda item: item[:2])
            if (not _clean(book) or not observed_quote(book, received) or book["symbol"] != symbol
                    or source_time(book["asof"]) != stamp
                    or any(other != book for tick, _, other in available if tick == stamp)):
                break
            books.append(dict(stage=phase, time=at.isoformat(), received=received.isoformat(),
                              source=STREAM, book=book))
            previous = at
        if len(books) == len(phases):
            selected[symbol] = dict(side=side, stages=books)
    if selected:
        result = dict(rules=RULES, tier=raw["tier"], alternatives=selected)
        if allocation_context:
            result["initial_submit_at"] = allocation_context.started.isoformat()
        return result
    return None


def replay(raw, when, *, allocation_context=None):
    """Revalidate provenance, source freshness and both clocks before exposing any paired books."""
    extra = raw["ranking_books"]
    rows = extra["alternatives"]
    if (not _clean(extra) or extra["rules"] != RULES or extra["tier"] != raw["tier"]
            or not isinstance(rows, dict) or not 1 <= len(rows) <= 2):
        return {}
    if allocation_context and source_time(extra.get("initial_submit_at")) != allocation_context.started:
        return {}
    session = get_trading_session(when.astimezone(EASTERN).date())
    phases, plans = _plans(raw, when, session, allocation_context)
    result = {}
    for symbol, pair in rows.items():
        if symbol not in plans or not _clean(pair) or len(pair["stages"]) != len(phases):
            return {}
        side, previous, checkpoints = plans[symbol]
        if pair["side"] != side:
            return {}
        for phase, at, item in zip(phases, checkpoints, pair["stages"]):
            receipt = source_time(item["received"])
            book = item["book"]
            if (not _clean(item) or not _clean(book) or item["stage"] != phase
                    or source_time(item["time"]) != at or item["source"] != STREAM
                    or not receipt or receipt > at or book["symbol"] != symbol):
                return {}
            quote = observed_quote(book, receipt)
            if not quote or not previous < quote.asof or not fresh(quote.asof, at, 30):
                return {}
            result[phase, symbol] = quote, at
            previous = at
    return result
