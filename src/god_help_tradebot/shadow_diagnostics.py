"""Post-session diagnostics on independent nominations and completed paper paths.

Only observations already captured by the two sidecars are used. The sampling key,
cohort definitions and delays do not depend on outcomes or data availability.
No account, live signal, training or promotion interface is exposed.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from math import isfinite
from statistics import fmean
from time import monotonic

from . import fallback_study, selection_audit
from .capture_health import impaired
from .execution_evidence import source_time
from .finalist_models import SIDES, TARGET
from .historical_inputs import valid_symbol
from .locked_validation import digest
from .research import read_json
from .schedule import EASTERN, get_trading_session
from .selection_audit import paper_target as _target
from .shadow_replay import DELAYS

RULES = "observed-selection-v1"
ERRORS = (OSError, ArithmeticError, AttributeError, ValueError, TypeError, KeyError, IndexError)


def _fallback(root, data, now, bad, check):
    """Only reuse the fallback study's verified, finished bracket paths."""
    today = now.astimezone(EASTERN).date()
    for path in sorted((data / "fallback").glob("????-??-??.jsonl")):
        check()
        day = date.fromisoformat(path.stem)
        session = get_trading_session(day)
        if (not session or session.market_close + timedelta(minutes=20) > now or (today-day).days > 365
                or path.stem in bad or impaired(data, day)):
            continue
        saved = root / "shadow" / "fallback" / (path.stem + ".json")
        if (any(p.is_symlink() for p in (path, path.parent, saved, saved.parent, saved.parent.parent))
                or saved.stat().st_size > 4 * 1024**2):
            raise ValueError("unverified fallback archive")
        report = read_json(saved)
        if not fallback_study._valid_cache(report, fallback_study._signature(path, session)):
            raise ValueError("changed fallback source")
        for row in report["rows"]:
            if row["time"][:10] != path.stem:
                raise ValueError("wrong fallback date")
            if row["arm"] == "bracket":
                # Do not retain capital simulations or annotations for a year of one-share paths.
                fields = ("time", "entry_time", "side", "symbol", "source", "entry", "exit", "net_per_share",
                          "status", "path_gap", "watched", "borrow", "impaired", "promotion_eligible", "post_entry",
                          "strategy", "ranks", "delayed", "synthetic", "inferred")
                brief = {k: row[k] for k in fields if k in row}
                brief["entry_delays"] = {k: {f: delayed[f] for f in fields if f in delayed}
                                         for k, delayed in row.get("entry_delays", {}).items()}
                yield brief


def _coverage(row):
    if not row:
        return "absent"
    if row.get("watched") is False:
        return "overflow"
    if row.get("impaired") or row.get("path_gap"):
        return "recording_gap"
    if row["status"] != "closed":
        return (row["status"] if row["status"] in ("no_entry_book", "anchor_lost", "unresolved",
                                                   "outside_window", "waiting", "open") else "unverified")
    if row["borrow"] != ("confirmed" if row["side"] == "short" else "not_required"):
        return "borrow_unconfirmed"
    if (row.get("promotion_eligible") is not False or row.get("path_gap") is not False
            or row["exit"] not in ("target", "stop", "closing_minute")
            or type(row["net_per_share"]) not in (int, float)
            or not isfinite(row["net_per_share"]) or not 0 < float(row["entry"]) < float("inf")):
        return "unverified"
    return "covered"


def _rank(row, tier):
    if tier == "main":
        return row["rank"] if row["main"] else None
    return row.get("ranks", {}).get("competition")


def _nominees(rows, tier, day):
    """One per stratum, direction and day. Break same-poll ties independently of quality."""
    groups = defaultdict(list)
    for row in rows:
        rank = _rank(row, tier)
        if rank is None:
            group = "excluded" if tier == "main" or row["strategy"] == "paradox" else "outside_joint_three"
        elif rank == 1:
            group = "first"
        else:
            group = "ranks_2_3" if rank <= 3 else "below_three"
        groups[group].append(row)
    for group, batch in groups.items():
        def key(r):
            return (source_time(r["time"]), digest([RULES, day, tier, r["side"], group,
                                                   r["symbol"], r.get("strategy"), _rank(r, tier)]))
        yield group, min(batch, key=key), len(batch)


def _observations(groups, tier):
    report = defaultdict(Counter)
    for day, batch in sorted(groups.items()):
        for group, pick, size in _nominees(batch, tier, day):
            counts = report[group]
            counts["available"] += size
            counts["sampled_dates"] += 1
            reason = _coverage(pick)
            counts[reason] += 1
            if reason == "covered":
                counts[pick["exit"]] += 1
    return {group: dict(counts) for group, counts in report.items()}


def _signal(rows, trade, tier):
    """First nomination of the same instrument/side before the observed paper fill."""
    eligible = [r for r in rows if r["symbol"] == trade["symbol"] and r["side"] == trade["side"]
                and _rank(r, tier) is not None and not r.get("post_entry")
                and source_time(r["time"]) <= source_time(trade["opened_at"])]
    return min(eligible, key=lambda r: source_time(r["time"]), default=None)


def _timing(signal, trade, counts):
    """Fixed offsets from the first executable shadow book, compared with the paper fill."""
    mark = source_time(trade["opened_at"])
    for delay in (0, *DELAYS):
        row = signal if not delay else signal.get("entry_delays", {}).get(str(delay))
        group = counts[str(delay)]
        label = _coverage(row)
        if label != "covered":
            group[label] += 1
            continue
        entered = source_time(row["entry_time"])
        if (row["symbol"] != trade["symbol"] or row["side"] != trade["side"]
                or entered < source_time(signal["time"])
                or entered < source_time(signal["entry_time"]) + timedelta(seconds=delay)):
            raise ValueError("unmatched entry comparison")
        relation = "earlier" if entered < mark else "later" if entered > mark else "same"
        group[relation] += 1
        group[relation + "_targets"] += row["exit"] == "target"
        group[relation + "_stops"] += row["exit"] == "stop"
        if _coverage(signal) == "covered":
            group["paired"] += 1
            group["gained"] += row["exit"] == "target" != signal["exit"]
            group["lost"] += signal["exit"] == "target" != row["exit"]


def _miss(trade, signal, rows, tier):
    if _target(trade):
        return "realized_target"
    if trade["trigger"] == "take_profit_order":
        return "target_trigger_below_full_return"
    if trade["partial"]:
        return "incomplete_paper_path"
    if _coverage(signal) != "covered":
        return "unverified_selection_path"
    if signal["exit"] == "target":
        if source_time(signal["entry_time"]) != source_time(trade["opened_at"]):
            return "different_entry_time"
        return "same_time_execution_difference"
    others = [r for r in rows if r["symbol"] != trade["symbol"] and not r.get("post_entry")
              and r["time"] == signal["time"] and _rank(r, tier) is not None]
    if any(_coverage(r) == "covered" and r["exit"] == "target" for r in others):
        return "same_scan_alternative_target"
    if any(_coverage(r) != "covered" for r in others):
        return "incomplete_comparison"
    if trade["trigger"] == "broker_stop_exit":
        return "stop"
    return "closing_or_other_exit"


def _deterioration(trades):
    """Warning only, latest five vs previous five, in the same paper cohort."""
    report = dict(status="collecting", sessions=len(trades), required=10)
    if len(trades) < 10:
        return report
    prior, recent = trades[-10:-5], trades[-5:]
    def stats(rows):
        return dict(targets=sum(map(_target, rows)), average_gross_pct=fmean(t["realized_pct"] for t in rows),
                    stops=sum(t["trigger"] == "broker_stop_exit" for t in rows))
    left, right = stats(prior), stats(recent)
    warning = (right["average_gross_pct"] < min(0., left["average_gross_pct"])
               and (right["targets"] < left["targets"] or right["stops"] > left["stops"]))
    return dict(report, previous=left, recent=right, status="watch" if warning else "no_warning")


def _paper(campaigns, groups, tier):
    counts, categories, timing = Counter(), Counter(), defaultdict(Counter)
    progress = []
    for day, trade in sorted(campaigns.items()):
        rows = groups.get(day, [])
        match = _signal(rows, trade, tier)
        if match:
            _timing(match, trade, timing)
            counts["matched"] += 1
            counts["rank_one"] += _rank(match, tier) == 1
            counts["top_three"] += _rank(match, tier) <= 3
            counts["covered"] += _coverage(match) == "covered"
        categories[_miss(trade, match, rows, tier)] += 1
        counts["target_trigger"] += trade["trigger"] == "take_profit_order"
        counts["realized_target"] += _target(trade)
        if not _target(trade):
            close = trade["trigger"] == "closing_minute" and trade["realized_pct"] > 0
            counts["positive_close_on_miss"] += close
            progress.append(min(1., trade["realized_pct"] / (100 * TARGET[tier])) if close else 0.)
    return dict(sessions=len(campaigns), funnel=dict(counts), attribution=dict(categories),
                gross_close_fraction_per_miss=fmean(progress) if progress else None,
                entry_time={delay: dict(values) for delay, values in timing.items()})


def _interaction(campaigns, peers):
    """The earliest other-tier original joint leader only. Post-entry is never actionable."""
    result = defaultdict(Counter)
    for day, trade in campaigns.items():
        row = peers.get(day)
        if not row:
            result["absent"]["sessions"] += 1
            continue
        post = row.get("post_entry") or source_time(row["time"]) > source_time(trade["opened_at"])
        label = ("post_entry_" if post else "before_fill_") + row["side"]
        counts = result[label]
        counts["sessions"] += 1
        reason = _coverage(row)
        counts[reason] += 1
        if reason == "covered":
            counts["both_target"] += _target(trade) and row["exit"] == "target"
            counts["only_other_target"] += not _target(trade) and row["exit"] == "target"
            counts["only_paper_target"] += _target(trade) and row["exit"] != "target"
            counts["neither_target"] += not _target(trade) and row["exit"] != "target"
    return {k: dict(v) for k, v in result.items()}


def _cohorts(main, fallback, campaigns, bad, now, check):
    groups, peers = defaultdict(lambda: defaultdict(list)), defaultdict(dict)
    for tier, rows in (("main", main), ("fallback", fallback)):
        for i, row in enumerate(rows):
            if i % 500 == 0:
                check()
            if tier == "main" and row["cohort"] != "forward":
                continue
            stamp = source_time(row["time"]).astimezone(EASTERN)
            day = stamp.date().isoformat()
            session = get_trading_session(stamp.date())
            if day in bad or not session or session.market_close + timedelta(minutes=20) > now:
                continue
            rank, side = _rank(row, tier), row["side"]
            if (side not in SIDES or not valid_symbol(row["symbol"]) or row.get("promotion_eligible") is not False
                    or any(row.get(k, False) is not False for k in ("synthetic", "delayed", "inferred"))
                    or tier == "main" and (type(row["main"]) is not bool or row["source"] != "recorded_books")
                    or tier == "fallback" and row["source"] != fallback_study.SOURCE
                    or not session.market_open <= stamp < session.exit_time
                    or rank is not None and (type(rank) is not int or rank < 1)):
                raise ValueError("invalid shadow nomination")
            phase = "after" if row.get("post_entry") else "first"
            groups[tier, side, phase][day].append(row)
            if rank == 1:
                previous = peers[tier].get(day)
                if not previous or stamp < source_time(previous["time"]):
                    peers[tier][day] = row
                elif stamp == source_time(previous["time"]):
                    raise ValueError("duplicate leader")
    results = {}
    for tier, other in (("main", "fallback"), ("fallback", "main")):
        for side in SIDES:
            check()
            first = groups[tier, side, "first"]
            trades = {day: row for day, row in campaigns.items() if row["tier"] == tier and row["side"] == side
                      and day not in bad and (session := get_trading_session(date.fromisoformat(day)))
                      and session.market_close + timedelta(minutes=20) <= now}
            results[tier + "_" + side] = dict(
                observed=_observations(first, tier),
                after_entry=_observations(groups[tier, side, "after"], tier),
                paper=_paper(trades, first, tier), other_tier=_interaction(trades, peers[other]))
    return results


def review(root, data, now, recorded, campaigns, bad, pending, report, deadline):
    """Optional diagnostics cannot prevent the existing research pipeline from publishing."""
    def check():
        if monotonic() >= deadline:
            raise TimeoutError

    result = dict(rules=RULES, promotion_eligible=False, status="collecting",
                  method="One fixed observation per side, stratum and date from the first matching scan. "
                         "Same-poll ties use a stable hash without prices, coverage or outcomes. "
                         "Excluded means a range control or retired paradox. Missing paths stay missing. "
                         "Compare independent one-share paths with gross paper outcomes descriptively. "
                         "Entry times use first book and fixed delays against the corresponding paper fill. "
                         "Mismatch labels indicate associations only. Peer picks reflect different windows. "
                         "A warning compares the latest five paper results to the preceding five after lock. "
                         "No gate, trade, promotion, retry or logger credit.")
    try:
        if not report.get("locked_at") or report.get("status") == "invalid":
            return dict(result, status="waiting_for_inputs")
        start = source_time(report["locked_at"]).astimezone(EASTERN).date().isoformat()
        # The paper warning uses completed fills, independently of shadow capture quality.
        recent = {d: r for d, r in sorted(campaigns.items())
                  if d > start and (session := get_trading_session(date.fromisoformat(d)))
                  and session.market_close + timedelta(minutes=20) <= now}
        result["warning_after"] = start
        result["deterioration"] = {
            tier + "_" + side: _deterioration([r for r in recent.values() if r["tier"] == tier and r["side"] == side])
            for tier in ("main", "fallback") for side in SIDES}
        result["watch"] = [k for k, row in result["deterioration"].items() if row["status"] == "watch"]
        if pending or report["status"] != "collecting":
            return dict(result, status="waiting_for_inputs")
        check()
        # A legacy opening capture may have neither a recorded ordinal nor a
        # tier. Withhold that date rather than silently backfilling from a later pick.
        missing = {row["time"][:10] for row in recorded if row.get("cohort") == "forward"
                   and ("main" not in row or "rank" not in row)}
        bad = bad.union(missing)
        result["unranked_dates"] = len(missing)
        fallback = _fallback(root, data, now, bad, check)
        cohorts = _cohorts(recorded, fallback, campaigns, bad, now, check)
        sealed = selection_audit.review(root, report, check, recent)
        result.update(cohorts=cohorts, sealed_blocks=sealed)
        result["excluded_dates"] = len(bad)
        if any(r["paper"]["sessions"] for r in result["cohorts"].values()):
            result["status"] = "observed"
        digest(result)  # Reject non-finite output before publication.
        return result
    except TimeoutError:
        return dict(result, status="deferred")
    except ERRORS as error:
        return dict(rules=RULES, promotion_eligible=False, status="invalid", error=type(error).__name__)
