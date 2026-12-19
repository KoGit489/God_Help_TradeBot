"""Fixed fallback comparisons on prospective observations. No selection or order authority."""
from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
from statistics import mean, median
from time import monotonic

from .catalysts import PATTERNS
from .execution_evidence import entry_report_known, fresh, observed_quote, source_time
from .exits import FALLBACK_TARGET
from .float_evidence import ShareEvidence, fingerprint
from .observed_specialists import _tags
from .shadow_replay import DELAYS, _rows
from .shadow_sim import gave_back
from .target_objective import summarize_tier

MODELS = ("competition", "competition_long", "competition_short")
CHECKS = ("book_rejected", "unaffordable", "direction_reversed", "not_examined", "viable", "selected")


def _sources(path):
    data = path.parent.parent
    return data / path.name, data / "fundamentals" / path.name


def signature_inputs(path):
    primary, shares = _sources(path)
    if any(p.is_symlink() or p.parent.is_symlink() for p in (primary, shares)):
        raise ValueError("unsafe fallback supplemental inputs")
    stat = primary.stat() if primary.is_file() else None
    return (stat and (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns), fingerprint(shares))


def annotate(path, session, rows, deadline):
    """Describe *already frozen* contenders using evidence received by their decision.

    The paper submission/check labels arrive later. They only explain outcomes
    and may never change which candidates, entry books, or exits we evaluate.
    """
    ranked = [r for r in rows if r.get("ranks")]
    if not ranked:
        return
    symbols = {r["symbol"] for r in ranked}
    primary, fundamentals = _sources(path)
    shares = ShareEvidence()
    shares.load(fundamentals, symbols, session.exit_time)
    catalysts, news, books = defaultdict(set), defaultdict(set), defaultdict(list)
    for index, (when, raw) in enumerate(_rows(primary)):
        if index % 100 == 0 and monotonic() >= deadline:
            raise TimeoutError
        if when.date() != session.session_date or any(
                raw.get(k, False) is not False for k in ("synthetic", "delayed", "inferred")):
            continue
        for symbol, datum in (raw.get("short_interest") or {}).items():
            if symbol in symbols:
                shares.add(datum, symbol, when)
        trace = raw.get("decision_trace")
        if isinstance(trace, dict) and trace.get("tier") == "fallback" and trace.get("version") == 1:
            for item in trace.get("contenders") or []:
                if not isinstance(item, dict) or item.get("status") not in CHECKS:
                    continue
                for r in ranked:
                    if (not r["post_entry"] and item.get("symbol") == r["symbol"] and item.get("side") == r["side"]
                            and fresh(source_time(r["time"]), when, 120)):
                        r.setdefault("first_check", item["status"])
        for symbol, signals in (raw.get("confirmations") or {}).items():
            if symbol not in symbols or not isinstance(signals, dict):
                continue
            for direction, report in signals.items():
                if (direction not in ("bullish", "bearish") or not isinstance(report, dict)
                        or report.get("delayed") or not entry_report_known(report, when, max_age_seconds=120)):
                    continue
                stamp = source_time(report["asof"])
                for tag in _tags(report, symbol, stamp):
                    catalysts[symbol].add((when, source_time(tag["asof"]), tag["category"]))
                n, score = report.get("news_article_count"), report.get("news_score")
                if type(n) is int and n > 0 and type(score) in (int, float) and 0 <= score <= 1 and score != .5:
                    positive = (score > .5) == (direction == "bullish")
                    news[symbol].add((when, stamp, "long" if positive else "short"))
        for q in raw.get("quotes") or []:
            if not isinstance(q, dict) or q.get("symbol") not in symbols or q.get("delayed"):
                continue
            for r in ranked:
                if r["symbol"] != q["symbol"] or not fresh(when, source_time(r["time"]), 30):
                    continue
                quote = observed_quote(q, when)
                if quote and fresh(quote.asof, source_time(r["time"]), 30):
                    candidates = books[r["symbol"], r["time"]]
                    if not candidates or candidates[-1].asof < quote.asof:
                        candidates.append(quote)
    for r in ranked:
        symbol, side, at = r["symbol"], r["side"], source_time(r["time"])
        tags = []
        floated = shares.value(symbol, "float_shares", at)
        interest = shares.interest(symbol, at)
        volume = r.get("signal_volume")
        if floated and type(volume) in (int, float) and 0 < volume < 10**16 and volume == int(volume):
            r["float_turnover"] = volume / floated
            tags.append("float_observed")
        if interest is not None:
            tags.append("high_short_interest" if interest >= .1 else "lower_short_interest")
        events = {kind for when, stamp, kind in catalysts[symbol] if when < at and fresh(stamp, at, 86400)}
        if events:
            r["categories"] = sorted(events)
        for name, directions in (("catalyst", {PATTERNS[k][0] for k in events}),
                                 ("news", {s for when, t, s in news[symbol] if when < at and fresh(t, at, 120)})):
            if directions:
                tags.append(name + ("_mixed" if len(directions) > 1 else
                                    "_aligned" if side in directions else "_opposed"))
        prior = books[symbol, r["time"]]
        if len(prior) >= 2:
            a, b = prior[-2:]
            if b.bid > a.bid and b.bid_volume > a.bid_volume and b.ask - b.bid <= a.ask - a.bid:
                tags.append("liquidity_expansion")
            elif b.bid < a.bid and b.bid_volume < a.bid_volume and b.ask - b.bid >= a.ask - a.bid:
                tags.append("liquidity_withdrawal")
            if interest is not None and interest >= .1:
                peak = max(q.bid for q in prior[:-1])
                if b.bid > peak and b.bid_volume > a.bid_volume:
                    tags.append("squeeze_setup")
                elif peak > prior[0].bid and b.bid < prior[0].bid:
                    tags.append("failed_squeeze")
        e = r["evidence"]
        if type(e.get("active")) is bool:
            tags.append("active_history" if e["active"] else "sparse_history")
        r["specialists"] = tags


def _coverage(row, *, capital=False):
    path = row["capital"] if capital else row
    if row.get("watched", True) is False:
        return "overflow"
    if path["status"] != "closed":
        return path["status"]
    if path["path_gap"] or row.get("impaired"):
        return "recorder_gap"
    if row["borrow"] not in ("confirmed", "not_required"):
        return "borrow_" + row["borrow"]
    return "covered"


def _rate(row, capital=False):
    return (row["capital"]["net_per_deployed_dollar"] if capital else
            row["net_per_share"] / float(row["entry"]))


def _hit(row, capital=False):
    if capital:
        return row["capital"]["realized_target"]
    sign = 1 if row["side"] == "long" else -1
    price, basis = Decimal(row["exit_price"]), Decimal(row["entry"])
    return sign * (price - basis) >= basis * FALLBACK_TARGET


def _result(row, capital=False):
    return dict(main=False, realized_target=_hit(row, capital), net_pnl=_rate(row, capital),
                entry_dollars=1., closing_minute_fill=(row["capital"] if capital else row)["exit"] == "closing_minute")


def _objectives(rows, capital=False):
    valid = [_result(r, capital) for r in rows if _coverage(r, capital=capital) == "covered"]
    return summarize_tier(valid, False)


def _outcome(row):
    if _coverage(row) != "covered":
        return "unmeasured"
    return row["exit"] if row["exit"] in ("target", "stop") else "neither"


def forward_rows(rows):
    """Retain the entire ranking, including unavailable first choices."""
    frozen = []
    for r in rows:
        for model, rank in r.get("ranks", {}).items():
            outcome = _outcome(r)
            measured = outcome != "unmeasured"
            reason = r.get("exit") if measured else None
            frozen.append(dict(day=r["time"][:10], symbol=r["symbol"], side=r["side"], time=r["time"],
                               post_entry=r["post_entry"], rank=rank, model=model, outcome=outcome, exit=reason,
                               ambiguous_stop=False, net_return=_rate(r) if measured else None,
                               positive_close=reason == "closing_minute" and _rate(r) > 0 if measured else None))
    return sorted(frozen, key=lambda r: (r["day"], r["model"], r["rank"]))


def finalists(rows):
    """First 4% bracket roster only. Unavailable and unverified choices keep their original slots."""
    frozen = []
    for r in rows:
        if not r.get("ranks"):
            continue
        outcome = _outcome(r)
        measured = outcome != "unmeasured"
        for model, rank in r["ranks"].items():
            group = "joint" if model == "competition" else model.removeprefix("competition_")
            frozen.append(dict(day=r["time"][:10], group=("post_" if r["post_entry"] else "") + group,
                               rank=rank, symbol=r["symbol"], side=r["side"], time=r["time"], outcome=outcome,
                               net_return=_rate(r) if measured else None,
                               gave_back=gave_back(r) if measured else None, **r["finalist"]))
    return sorted(frozen, key=lambda r: (r["day"], r["group"], r["rank"]))


def _paired(matches):
    """One pre-committed symbol per model per date. Never compare different tickers or sides."""
    valid = [(base, alt) for base, alt in matches if _coverage(base) == _coverage(alt) == "covered"]
    budget = [(base, alt) for base, alt in matches
              if _coverage(base, capital=True) == _coverage(alt, capital=True) == "covered"]
    return dict(attempts=len(matches), paired_sessions=len(valid),
                current_targets=sum(a["exit"] == "target" for a, b in valid),
                alternative_targets=sum(b["exit"] == "target" for a, b in valid),
                current_stops_after_alternative_target=sum(
                    a["exit"] == "stop" and b["exit"] == "target" for a, b in valid),
                mean_current_minus_alternative_net_pct=(
                    100 * mean(_rate(a) - _rate(b) for a, b in valid) if valid else None),
                budget_pairs=len(budget), mean_current_minus_alternative_budget_pct=(
                    100 * mean(a["capital"]["net_per_dollar"] - b["capital"]["net_per_dollar"]
                               for a, b in budget) if budget else None))


def _stage(r, campaigns):
    actual = campaigns.get(r["time"][:10])
    if actual and actual["tier"] == "fallback" and source_time(actual["opened_at"]) >= source_time(r["time"]):
        if (actual["symbol"], actual["side"]) == (r["symbol"], r["side"]):
            return "paper_" + {"take_profit_order": "target", "broker_stop_exit": "stop",
                               "closing_minute": "closing_minute"}.get(actual["trigger"], "other")
        return r.get("first_check", "different_paper_pick")
    return r.get("first_check", "no_linked_paper_decision")


def _leaderboard(ranked, model, controls, campaigns):
    by_day, stages, ranks = defaultdict(dict), Counter(), {}
    for rank in (1, 2, 3):
        batch = [r for r in ranked if r["ranks"].get(model) == rank]
        for row in batch:
            by_day[row["time"][:10]][rank] = row
            if _coverage(row) == "covered" and row["exit"] == "target":
                stages[_stage(row, campaigns)] += 1
        ranks[str(rank)] = dict(selected=len(batch), coverage=dict(Counter(_coverage(r) for r in batch)),
                                one_share=_objectives(batch), budget=_objectives(batch, True))
    leaders = [group[1] for group in by_day.values()]
    complete = [v for v in by_day.values() if len(v) == 3 and all(_coverage(r) == "covered" for r in v.values())]
    pairs = [(r, controls[_key(r)]) for r in leaders if _key(r) in controls]
    tags = sorted({tag for r in leaders for tag in r["specialists"]})
    turnover = [r["float_turnover"] for r in leaders if "float_turnover" in r]
    return dict(ranks=ranks, complete_triples=len(complete),
                leader_hits_on_triples=sum(v[1]["exit"] == "target" for v in complete),
                missed_lower_rank_targets=sum(v[1]["exit"] != "target" and
                                              any(v[i]["exit"] == "target" for i in (2, 3)) for v in complete),
                target_attribution=dict(stages), legacy_3pct=_paired(pairs),
                fixed_delays={str(t): _paired([(r, r["entry_delays"][str(t)]) for r in leaders
                                               if str(t) in r.get("entry_delays", {})]) for t in DELAYS},
                median_float_turnover=median(turnover) if turnover else None,
                specialists={tag: _objectives([r for r in leaders if tag in r["specialists"]]) for tag in tags})


def _key(row):
    return row["time"], row["symbol"], row["side"], row["strategy"]


def compare(rows, campaigns):
    ranked = [r for r in rows if r.get("ranks")]
    controls = {_key(r): r for r in rows if r["arm"] == "legacy_bracket"}
    return dict(promotion_eligible=False,
                models={m: _leaderboard(ranked, m, controls, campaigns) for m in MODELS},
                method="Freeze each first pre-book roster. Keep joint, directional and post-entry samples separate. "
                       "Rank one is the only hypothetical selection. Lower-rank hits require three covered paths. "
                       "Compare the 4% bracket against 3% on the same signal and delays from its first book. "
                       "Each arm must have fresh books, closed paths and short availability where relevant. "
                       "Report gross realized targets first, then positive net closing progress over all misses. "
                       "No missing path substitution. Specialist descriptions overlap. Marks cannot prove fills.")
