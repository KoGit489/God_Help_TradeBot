"""Receipt-time news, order-book and squeeze studies on completed paper observations only."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from hashlib import sha256
from heapq import merge
import json
from pathlib import Path
from time import monotonic

from .execution_evidence import entry_report_known, fresh, observed_quote, source_time
from .historical_inputs import valid_symbol
from .research import read_json, write_json
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session
from .shadow_replay import _events, _rows, metrics
from .shadow_sim import FEE, RULES as SIM_RULES, SLIP, Path as Simulation

RULES = "observed-specialists-v1"
MODELS = {"positive_news": "long", "negative_news": "short", "liquidity_expansion": "long",
          "liquidity_withdrawal": "short", "squeeze_setup": "long", "failed_squeeze": "short"}


def _interest(row, symbol, now):
    """Only independently published short interest. Easy-to-borrow is not a short interest report."""
    if (not isinstance(row, dict) or row.get("symbol") != symbol or not row.get("source")
            or row.get("delayed") or not row.get("available_at")
            or not entry_report_known(row, now, max_age_seconds=31 * 86400)):
        return None
    shares, outstanding = row.get("shares_short"), row.get("float_shares")
    if type(shares) is not int or type(outstanding) is not int or outstanding <= 0 or shares < 0:
        return None
    return shares / outstanding


def _inputs(path, sidecar, symbols, session):
    end = session.market_open + OPENING_WINDOW
    for now, row in _rows(path, sidecar=sidecar):
        if now >= end:
            break
        if (now < session.market_open - timedelta(seconds=120) or row.get("delayed")
                or row.get("synthetic") or row.get("inferred")):
            continue
        if sidecar and row.get("source") != "webull_sandbox_stream":
            continue
        if not sidecar:
            for symbol, raw in (row.get("short_interest") or {}).items():
                if symbol in symbols and (fraction := _interest(raw, symbol, now)) is not None:
                    yield now, symbol, "interest", fraction
            for symbol, data in (row.get("confirmations") or {}).items():
                if symbol not in symbols or not isinstance(data, dict):
                    continue
                for direction, report in data.items():
                    if (direction not in ("bullish", "bearish") or not isinstance(report, dict)
                            or report.get("delayed") or not entry_report_known(report, now, max_age_seconds=120)):
                        continue
                    articles, score = report.get("news_article_count"), report.get("news_score")
                    if type(articles) is int and articles > 0 and type(score) in (float, int) and 0 <= score <= 1:
                        # The recorder stores a side-aligned score and flips bearish sentiment upstream.
                        yield now, symbol, "news", (direction, score, source_time(report["asof"]))
        if now < session.market_open:
            continue
        for raw in row.get("quotes", []):
            if (not isinstance(raw, dict) or raw.get("symbol") not in symbols or raw.get("delayed")
                    or (book := observed_quote(raw, now)) is None or book.asof < session.market_open):
                continue
            yield now, book.symbol, "book", book


def _nominations(paths, session, roster):
    """Choose the first qualifying candidate per setup. Equal times use ticker order, never outcomes."""
    by_side = {(r["symbol"], r["side"]): r for r in roster}
    symbols = {sym for sym, _ in by_side}
    selected, previous, opening, peaks, interest = {}, {}, {}, {}, {}
    measured = defaultdict(set)
    end = session.market_open + OPENING_WINDOW

    def nominate(name, symbol, signal, stamp):
        row = by_side.get((symbol, MODELS[name]))
        if row is None:
            return
        receipt = source_time(row["time"])
        start = max(signal, receipt)
        if not fresh(stamp, start, 120 if name.endswith("news") else 30):
            return
        # A book that supplied the signal cannot also be its simulated fill.
        start += timedelta(microseconds=1)
        if start >= end or name in selected and selected[name][:2] <= (start, symbol):
            return
        selected[name] = (start, symbol, dict(symbol=symbol, side=MODELS[name], time=start.isoformat(),
                                             profile=name, cohort="observed_specialist",
                                             short_evidence=row.get("short_evidence")))

    inputs = merge(*(_inputs(path, index == 1, symbols, session) for index, path in enumerate(paths)),
                   key=lambda event: event[0])
    for now, symbol, kind, data in inputs:
        if kind == "interest":
            measured["interest"].add(symbol)
            interest[symbol] = data
        elif kind == "news":
            direction, score, stamp = data
            measured["news"].add(symbol)
            if score > .5:
                nominate("positive_news" if direction == "bullish" else "negative_news", symbol, now, stamp)
        else:
            prior = previous.get(symbol)
            if prior and data.asof <= prior.asof:
                continue
            previous[symbol] = data
            if prior is None or not fresh(prior.asof, now, 30):
                opening[symbol] = peaks[symbol] = data.bid
                continue
            measured["books"].add(symbol)
            if (data.bid > prior.bid and data.bid_volume > prior.bid_volume
                    and data.ask - data.bid <= prior.ask - prior.bid):
                nominate("liquidity_expansion", symbol, now, data.asof)
            if (data.bid < prior.bid and data.bid_volume < prior.bid_volume
                    and data.ask - data.bid >= prior.ask - prior.bid):
                nominate("liquidity_withdrawal", symbol, now, data.asof)
            # A fixed descriptive threshold, never tuned to archived outcomes.
            if interest.get(symbol, 0) >= .10:
                if data.bid > peaks[symbol] and data.bid_volume > prior.bid_volume:
                    nominate("squeeze_setup", symbol, now, data.asof)
                elif peaks[symbol] > opening[symbol] and data.bid < opening[symbol]:
                    nominate("failed_squeeze", symbol, now, data.asof)
            peaks[symbol] = max(peaks[symbol], data.bid)
    return [r for _, _, r in selected.values()], {k: len(v) for k, v in measured.items()}


def _replay(paths, session, roster, deadline):
    picks, counts = _nominations(paths, session, roster)
    positions = defaultdict(list)
    for pick in picks:
        positions[pick["symbol"]].append(Simulation(pick, "recorded_books"))
    if positions:
        # Recompute each simulated execution starting at nomination, discarding the original path's fills.
        stream = merge(*(_events(path, set(positions), session, session.market_close, sidecar=index == 1)
                         for index, path in enumerate(paths)), key=lambda event: event["time"])
        for index, event in enumerate(stream):
            if index % 100 == 0 and monotonic() >= deadline:
                raise TimeoutError
            if not event.get("delayed"):
                for sim in positions[event["symbol"]]:
                    sim.observe(event)
    return dict(counts=counts, rows=[s.result(session.market_close) for group in positions.values() for s in group])


def _signature(paths, session, candidates):
    inputs = [(p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ctime_ns) if p.is_file() else None for p in paths]
    return sha256(json.dumps([RULES, SIM_RULES, str(SLIP), str(FEE), str(session), inputs, candidates],
                             sort_keys=True).encode()).hexdigest()


def observed_specialists(root: Path, completed: int, recorded: list[dict], data: Path, *, seconds=10) -> dict:
    """Completed primary recordings only. The comparison caches never enter the promotion ledger."""
    deadline = monotonic() + max(0, seconds)
    days = defaultdict(dict)
    for row in recorded:
        if (row.get("cohort") not in ("forward", "archived_scan") or row.get("promotion_eligible") is not False
                or row.get("side") not in ("long", "short") or not valid_symbol(row.get("symbol"))
                or (stamp := source_time(row.get("time"))) is None):
            continue
        stamp = stamp.astimezone(EASTERN)
        session = get_trading_session(stamp.date())
        if not session or not session.market_open <= stamp < session.market_open + OPENING_WINDOW:
            continue
        key = row["symbol"], row["side"]
        if key not in days[stamp.date()] or days[stamp.date()][key]["time"] > stamp.isoformat():
            days[stamp.date()][key] = dict(symbol=key[0], side=key[1], time=stamp.isoformat(),
                                           short_evidence=row.get("short_evidence"))
    covered, invalid, pending, results = Counter(), [], [], []
    for day, group in sorted(days.items()):
        name = day.isoformat()
        session = get_trading_session(day)
        paths = [base / (name + ".jsonl") for base in (data, data / "shadow")]
        target = root / "shadow" / "specialists" / (name + ".json")
        candidates = [group[k] for k in sorted(group)]
        try:
            if any(p.is_symlink() or p.parent.is_symlink() for p in paths):
                raise ValueError("unsafe data path")
            sign = _signature(paths, session, candidates)
            previous = read_json(target, {})
            if previous.get("signature") != sign:
                if monotonic() >= deadline:
                    raise TimeoutError
                previous = _replay(paths, session, candidates, deadline)
                if _signature(paths, session, candidates) != sign:
                    raise TimeoutError
                previous.update(signature=sign, promotion_eligible=False)
                write_json(target, previous, compact=True)
            covered.update(previous["counts"])
            results.extend(previous["rows"])
        except TimeoutError:
            pending.append(name)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, ArithmeticError):
            invalid.append(name)
    status = "incomplete" if invalid else "processing" if pending else "audited" if days else "waiting_for_data"
    return dict(rules=RULES, promotion_eligible=False, status=status, completed_days=completed,
                roster_days=len(days), invalid_days=invalid, pending_days=pending,
                observed_symbol_days={k: covered[k] for k in ("news", "books", "interest")},
                setups={name: metrics(r for r in results if r["profile"] == name)[side]
                        for name, side in MODELS.items()} if status == "audited" else {},
                method="First opening setup per side and model per day. News is observed directional sentiment "
                       "with articles, not proof of a corporate event. Book expansion requires rising bid and "
                       "size without widening. Withdrawal requires a falling bid and size without narrowing. "
                       "Squeeze hypotheses require dated short interest of at least 10% of float and a rising "
                       "bid with size or a failed rise. No inference from borrow availability. Fills require "
                       "a later book. Confirmed short availability and complete paths are required for rates.")
