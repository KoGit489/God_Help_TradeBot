"""Receipt-time headline, float, order-book and squeeze studies on completed paper observations only."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from hashlib import sha256
from heapq import merge
import json
from pathlib import Path
import re
from statistics import median
from time import monotonic

from .catalysts import MAX_EVENTS, PATTERNS, SOURCES
from .execution_evidence import entry_report_known, fresh, observed_quote, source_time
from .float_evidence import ShareEvidence, fingerprint
from .historical_inputs import valid_symbol
from .research import read_json, write_json
from .schedule import EASTERN, OPENING_WINDOW, get_trading_session
from .shadow_replay import _events, _rows, metrics
from .shadow_sim import FEE, RULES as SIM_RULES, SLIP, Path as Simulation

RULES = "observed-specialists-v2"
MODELS = {"positive_news": "long", "negative_news": "short", "liquidity_expansion": "long",
          "liquidity_withdrawal": "short", "squeeze_setup": "long", "failed_squeeze": "short",
          "positive_catalyst": "long", "negative_catalyst": "short",
          **{f"{period}_float_turnover_{side}": side for period in ("preopen", "regular")
             for side in ("long", "short")}}


def _tags(report, symbol, now):
    """Reject unattributed or future material. One confirmation may contain conflicting headlines."""
    items = report.get("catalysts")
    if not isinstance(items, list) or len(items) > MAX_EVENTS:
        return []
    return [item for item in items
            if isinstance(item, dict) and item.get("symbol") == symbol and item.get("source") in SOURCES
            and isinstance(item.get("category"), str) and item["category"] in PATTERNS
            and isinstance(item.get("event_id"), str) and re.fullmatch(r"[a-f0-9]{24}", item["event_id"])
            and item.get("delayed", False) is False and item.get("available_at")
            and entry_report_known(item, now, max_age_seconds=86400)]


def _volumes(row, sidecar, symbols, session, now):
    # The paper loop can re-record a pre-open scan at the bell. Take the
    # original observation clock from the shadow roster whenever available.
    observed = source_time(row.get("observed_at", None if sidecar else now))
    if not fresh(observed, now, 60):
        return
    snapshots = [row.get("snapshot")] if sidecar else row.get("snapshots")
    if not isinstance(snapshots, list):
        return
    for snap in snapshots:
        if (not isinstance(snap, dict) or not isinstance(snap.get("symbol"), str) or snap["symbol"] not in symbols
                or sidecar and row.get("symbol") != snap["symbol"]
                or any(snap.get(k, False) is not False for k in ("synthetic", "inferred", "delayed"))
                or not entry_report_known({"asof": observed, **snap}, now, max_age_seconds=60)):
            continue
        stamp = source_time(snap.get("asof", observed))
        if stamp > observed:
            continue
        if stamp < session.market_open:
            # The DAY_1 screener can carry yesterday's volume before the bell.
            volume = snap.get("extended_volume")
        else:
            volume = snap.get("volume")
        if type(volume) in (int, float) and 0 < volume < 10**16 and int(volume) == volume:
            yield now, snap["symbol"], "volume", (stamp, int(volume))


def _inputs(path, sidecar, symbols, session, *, use_volume, deadline):
    end = session.market_open + OPENING_WINDOW
    for index, (now, row) in enumerate(_rows(path, sidecar=sidecar)):
        if index % 100 == 0 and monotonic() >= deadline:
            raise TimeoutError
        if now >= end:
            break
        if (now < session.market_open - timedelta(seconds=120) or row.get("delayed")
                or row.get("synthetic") or row.get("inferred")):
            continue
        if use_volume and row.get("source") != "webull_sandbox_stream":
            yield from _volumes(row, sidecar, symbols, session, now)
        if sidecar and row.get("source") != "webull_sandbox_stream":
            continue
        if not sidecar:
            if isinstance(row.get("short_interest"), dict):
                for symbol, raw in row["short_interest"].items():
                    if symbol in symbols:
                        yield now, symbol, "interest", raw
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
                        if tags := _tags(report, symbol, source_time(report["asof"])):
                            yield now, symbol, "catalysts", tags
        if now < session.market_open:
            continue
        for raw in row.get("quotes", []):
            if (not isinstance(raw, dict) or raw.get("symbol") not in symbols or raw.get("delayed")
                    or (book := observed_quote(raw, now)) is None or book.asof < session.market_open):
                continue
            yield now, book.symbol, "book", book


def _nominations(paths, session, roster, shares, deadline):
    """First qualifying candidate per setup. Ties use float turnover where applicable, then ticker."""
    by_side = {(r["symbol"], r["side"]): r for r in roster}
    symbols = {sym for sym, _ in by_side}
    selected, previous, opening, peaks, volumes = {}, {}, {}, {}, {}
    turnover = defaultdict(list)
    measured = defaultdict(set)
    end = session.market_open + OPENING_WINDOW

    def nominate(name, symbol, signal, stamp, *, priority=0, categories=()):
        row = by_side.get((symbol, MODELS[name]))
        if row is None:
            return
        receipt = source_time(row["time"])
        start = max(signal, receipt)
        age = 86400 if categories else 120 if name.endswith("news") else 60 if priority else 30
        if not fresh(stamp, start, age):
            return
        # A book that supplied the signal cannot also be its simulated fill.
        start += timedelta(microseconds=1)
        key = start, -priority, symbol
        if start >= end or name in selected and selected[name][0] <= key:
            return
        selected[name] = (key, dict(symbol=symbol, side=MODELS[name], time=start.isoformat(),
                                    profile=name, cohort="observed_specialist", categories=categories,
                                    short_evidence=row.get("short_evidence")))

    # Evaluate share statistics at the first roster receipt per symbol/side.
    # An update after that instant cannot improve that ranking in hindsight.
    decisions = sorted((source_time(r["time"]), r["symbol"], "roster", r["side"]) for r in roster)
    inputs = merge(*(_inputs(path, index == 1, symbols, session, deadline=deadline,
                            use_volume=index == 1 or not paths[1].is_file())
                     for index, path in enumerate(paths)), decisions,
                   key=lambda event: event[0])
    for now, symbol, kind, data in inputs:
        if kind == "interest":
            shares.add(data, symbol, now)
        elif kind == "volume":
            last = volumes.get(symbol)
            if last is None or last[0] < data[0]:
                volumes[symbol] = data
            elif last[0] == data[0] and last[1] != data[1]:
                volumes[symbol] = (last[0], None)
        elif kind == "roster":
            public = shares.value(symbol, "float_shares", now)
            short = shares.value(symbol, "shares_short", now)
            if short is not None:
                measured["shares_short"].add(symbol)
            if public:
                measured["float_shares"].add(symbol)
                if short is not None:
                    measured["interest"].add(symbol)
                stamp, volume = volumes.get(symbol, (None, None))
                if volume and fresh(stamp, now, 60):
                    window = "preopen" if stamp < session.market_open else "regular"
                    name = f"{window}_float_turnover_{data}"
                    turnover[name].append(volume / public)
                    nominate(name, symbol, now, stamp, priority=volume / public)
        elif kind == "catalysts":
            measured["catalysts"].add(symbol)
            for tag in data:
                measured[tag["category"]].add(symbol)
            sides = {PATTERNS[tag["category"]][0] for tag in data}
            if len(sides) == 1:
                model = "positive_catalyst" if "long" in sides else "negative_catalyst"
                nominate(model, symbol, now, min(source_time(tag["asof"]) for tag in data),
                         categories=sorted({tag["category"] for tag in data}))
            else:
                measured["conflicting_catalysts"].add(symbol)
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
            interest = shares.interest(symbol, now)
            if interest is not None:
                for field in ("shares_short", "float_shares", "interest"):
                    measured[field].add(symbol)
            if interest is not None and interest >= .10:
                if data.bid > peaks[symbol] and data.bid_volume > prior.bid_volume:
                    nominate("squeeze_setup", symbol, now, data.asof)
                elif peaks[symbol] > opening[symbol] and data.bid < opening[symbol]:
                    nominate("failed_squeeze", symbol, now, data.asof)
            peaks[symbol] = max(peaks[symbol], data.bid)
    return [r for _, r in selected.values()], {k: len(v) for k, v in measured.items()}, dict(turnover)


def _replay(paths, session, roster, deadline, fundamentals):
    shares = ShareEvidence()
    shares.load(fundamentals, {r["symbol"] for r in roster}, session.market_open + OPENING_WINDOW)
    picks, counts, turnover = _nominations(paths, session, roster, shares, deadline)
    positions = defaultdict(list)
    for pick in picks:
        sim = Simulation(pick, "recorded_books")
        if pick["categories"]:
            sim.row["categories"] = pick["categories"]
        positions[pick["symbol"]].append(sim)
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
    return dict(counts=counts, share_quality=dict(shares.quality, conflicts=len(shares.conflicts)), turnover=turnover,
                rows=[s.result(session.market_close) for group in positions.values() for s in group])


def _signature(paths, session, candidates, fundamentals):
    inputs = [(p.stat().st_size, p.stat().st_mtime_ns, p.stat().st_ctime_ns) if p.is_file() else None for p in paths]
    inputs.append(fingerprint(fundamentals))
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
    quality, turnover = Counter(), defaultdict(list)
    for day, group in sorted(days.items()):
        name = day.isoformat()
        session = get_trading_session(day)
        paths = [base / (name + ".jsonl") for base in (data, data / "shadow")]
        fundamentals = data / "fundamentals" / (name + ".jsonl")
        sources = [*paths, fundamentals]
        target = root / "shadow" / "specialists" / (name + ".json")
        candidates = [group[k] for k in sorted(group)]
        try:
            if any(p.is_symlink() or p.parent.is_symlink() for p in sources):
                raise ValueError("unsafe data path")
            sign = _signature(paths, session, candidates, fundamentals)
            previous = read_json(target, {})
            if previous.get("signature") != sign:
                if monotonic() >= deadline:
                    raise TimeoutError
                previous = _replay(paths, session, candidates, deadline, fundamentals)
                if _signature(paths, session, candidates, fundamentals) != sign:
                    raise TimeoutError
                previous.update(signature=sign, promotion_eligible=False)
                write_json(target, previous, compact=True)
            covered.update(previous["counts"])
            quality.update(previous["share_quality"])
            for model, values in previous["turnover"].items():
                turnover[model].extend(values)
            results.extend(previous["rows"])
        except TimeoutError:
            pending.append(name)
        except (ValueError, KeyError, TypeError, AttributeError, OSError, ArithmeticError):
            invalid.append(name)
    status = "incomplete" if invalid else "processing" if pending else "audited" if days else "waiting_for_data"
    return dict(rules=RULES, promotion_eligible=False, status=status, completed_days=completed,
                roster_days=len(days), invalid_days=invalid, pending_days=pending,
                observed_symbol_days={k: covered[k] for k in ("news", "books", "interest", "shares_short",
                                                             "float_shares", "catalysts", "conflicting_catalysts")},
                share_quality=dict(quality),
                catalyst_categories={tag: dict(side=side, observed_symbol_days=covered[tag])
                                     for tag, (side, _) in PATTERNS.items()},
                float_turnover={name: dict(observations=len(turnover[name]),
                                           median_volume_over_float=median(turnover[name]) if turnover[name] else None)
                                for name in MODELS if "_float_turnover_" in name} if status == "audited" else {},
                setups={name: metrics(r for r in results if r["profile"] == name)[side]
                        for name, side in MODELS.items()} if status == "audited" else {},
                method="First opening setup per side and model per day. News is observed directional sentiment "
                       "with articles. Catalyst tags describe ticker-associated headlines within 24h, without "
                       "verifying materiality. Float turnover compares cumulative screener volume with dated float "
                       "at roster receipt, separately for pre-open and regular snapshots. Share observations age "
                       "out after 31 days. Book expansion requires rising bid and "
                       "size without widening. Withdrawal requires a falling bid and size without narrowing. "
                       "Squeeze hypotheses require dated short interest of at least 10% of float and a rising "
                       "bid with size or a failed rise. No inference from borrow availability. Fills require "
                       "a later book. Confirmed short availability and complete paths are required for rates.")
