"""Join captured opening decisions, hypothetical paths and actual priced paper campaigns."""
from __future__ import annotations

from collections import Counter
from datetime import timedelta

from .execution_evidence import source_time
from .historical_inputs import valid_symbol
from .schedule import OPENING_WINDOW, REDUCED_WINDOW

STATES = {"book_rejected", "direction_reversed", "trend_rejected", "unaffordable", "not_examined",
          "confirmation_rejected", "confirmation_pending", "selected"}


def decision_context(rows, session, asof):
    """Store what was known through the first main submission. No IDs, quantities or account data."""
    bell = session.market_open
    seen, checked, first = set(), {}, []
    submitted = None
    polls = traces = 0
    for stamp, row in rows:
        if stamp > asof or stamp >= bell + REDUCED_WINDOW:
            break
        if stamp < bell - timedelta(minutes=30):
            continue
        if stamp < bell + OPENING_WINDOW and isinstance(row.get("snapshots"), list) and row["snapshots"]:
            polls += 1
            seen.update(s["symbol"] for s in row["snapshots"] if isinstance(s, dict)
                        and isinstance(s.get("symbol"), str) and valid_symbol(s["symbol"]))
        trace = row.get("decision_trace")
        if (stamp < bell or not isinstance(trace, dict) or trace.get("version") != 1
                or trace.get("tier") != "main" or row.get("allocation_check")):
            continue
        traces += 1
        roster = []
        candidates = trace.get("contenders")
        for item in candidates if isinstance(candidates, list) else ():
            if not isinstance(item, dict):
                continue
            symbol, side, rank = item.get("symbol"), item.get("side"), item.get("side_rank")
            status = item.get("status")
            if (not isinstance(symbol, str) or not valid_symbol(symbol) or side not in ("long", "short")
                    or type(rank) is not int or not 1 <= rank <= 3 or not isinstance(status, str) or status not in STATES):
                continue
            mark = dict(symbol=symbol, side=side, rank=rank, status=status, at=stamp.isoformat())
            roster.append(mark)
            if status != "not_examined" or (symbol, side) not in checked:
                checked[symbol, side] = mark
        if not first and roster and stamp < bell + OPENING_WINDOW:
            first = roster
        choice = trace.get("entry")
        if (isinstance(choice, dict) and choice.get("fallback") is False and choice.get("side") in ("BUY", "SHORT")
                and isinstance(choice.get("symbol"), str) and valid_symbol(choice["symbol"])):
            submitted = dict(symbol=choice["symbol"], side="long" if choice["side"] == "BUY" else "short",
                             at=stamp.isoformat())
            break
    return dict(polls=polls, traces=traces, discovered=sorted(seen), first=first,
                checked=list(checked.values()), submitted=submitted)


def _match(item, symbol, side):
    return item and item["symbol"] == symbol and item["side"] == side


def _stage(row, ctx, actual):
    symbol, side = row["symbol"], row["side"]
    submitted = ctx.get("submitted")
    if not ctx.get("traces"):
        return "no_decision_evidence"
    if submitted and source_time(submitted["at"]) < source_time(row["time"]):
        return "observed_after_submission"
    if _match(submitted, symbol, side):
        if not _match(actual, symbol, side) or actual["tier"] != "main":
            return "submitted_without_linked_paper_result"
        if source_time(actual["opened_at"]) < source_time(submitted["at"]):
            return "inconsistent_fill_time"
        if actual["trigger"] == "take_profit_order":
            return "paper_target_exit"
        if actual["trigger"] == "broker_stop_exit":
            return "paper_stop_exit"
        return "paper_other_exit"
    mark = next((m for m in ctx["checked"] if _match(m, symbol, side)
                 and source_time(m["at"]) >= source_time(row["time"])), None)
    if mark:
        if mark["status"] == "selected":
            return "selected_without_recorded_submission"
        if mark["status"] == "not_examined" and submitted:
            return "another_pick_submitted"
        return mark["status"]
    if row.get("reach_ready") is False:
        f = row.get("features", {})
        if f.get("prior_session_range") is None or f.get("premarket_range") is None:
            return "range_history_missing"
        return "range_below_minimum"
    return "outside_recorded_checks"


def report(rows, contexts, campaigns, comparison, impaired_days=()):
    """Diagnose stages without assuming that an unobserved or late opportunity was tradable."""
    sides = {}
    for side in ("long", "short"):
        cohort = {(r["time"][:10], r["symbol"]): r for r in rows
                  if r["cohort"] == "forward" and r["side"] == side and r["time"][:10] not in impaired_days}
        covered = {key: r for key, r in cohort.items() if r["status"] == "closed" and not r["path_gap"]
                   and r["borrow"] == ("confirmed" if side == "short" else "not_required")}
        stages, ranks, timing = Counter(), Counter(), Counter()
        for (day, symbol), path in covered.items():
            if path.get("exit") != "target":
                continue
            ctx = contexts.get(day, {})
            actual = campaigns.get(day)
            stage = _stage(path, ctx, actual)
            stages[stage] += 1
            rank = next((m["rank"] for m in ctx.get("first", []) if _match(m, symbol, side)
                         and source_time(m["at"]) >= source_time(path["time"])), None)
            ranks[str(rank) if rank else "not_in_first_recorded_three"] += 1
            if stage.startswith("paper_"):
                lag = (source_time(actual["opened_at"]) - source_time(path["entry_time"])).total_seconds()
                timing["paper_later" if lag > 0 else "paper_earlier" if lag < 0 else "same_time"] += 1
        historical = Counter()
        for r in comparison.get("forward_rows", []):
            if r["model"] != "expanded" or r["outcome"] != "target" or r["side"] != side:
                continue
            key = r["day"], r["symbol"]
            ctx = contexts.get(r["day"], {})
            if not ctx.get("polls") or r["day"] in impaired_days:
                historical["scan_unavailable"] += 1
            elif r["symbol"] not in ctx["discovered"]:
                historical["absent_from_recorded_scans"] += 1
            elif key not in cohort:
                historical["seen_without_matching_shadow"] += 1
            elif key not in covered:
                historical["shadow_unverified"] += 1
            else:
                historical["shadow_" + covered[key]["exit"]] += 1
        sides[side] = dict(candidates=len(cohort), covered=len(covered), covered_sessions=len({d for d, _ in covered}),
                           shadow_targets=sum(stages.values()), stages=dict(stages), first_side_rank=dict(ranks),
                           matched_entry_timing=dict(timing), expanded_bar_targets=dict(historical))
    return dict(promotion_eligible=False, by_side=sides, interrupted_days=sorted(impaired_days),
                decision_sessions=sum(bool(ctx.get("traces")) for ctx in contexts.values()),
                method="Count each observed symbol, side and session once. Only covered one-share target paths "
                       "with verified borrow where required enter the breakdown. Show the last observed check "
                       "through first submission and the first recorded top three per side. Match actual outcomes "
                       "only to recorded main paper fills. The separate bar comparison includes warmup and cannot "
                       "prove a feasible trade, missed profit or cause of a difference.")
