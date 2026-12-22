"""Descriptive, per-session feedback. No trading controls or promotion decisions.

Rebuild from closed positions and the board grades known at that point in a
replay. There is no sequence of overlapping window votes to accumulate.
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from math import isfinite, sqrt
from typing import Any, Iterable

from .config import STRATEGY_EPOCH
from .logger_evidence import LOGGER_RULES, MAIN_SIDES, MODELED_FEE_PER_SHARE, net_pnl, realized_target
from .target_objective import miss_inputs, valid_miss
from .topmovers import MOVER_RANK_RULES, trade_day

RULES = "settled-session-feedback-v1"
WINDOW = 20  # Four of the existing five-session batches. Fixed before seeing outcomes.
GOAL = 4 / 5
Row = dict[str, Any]


def _counts(rows: list[Row], key: str) -> Row:
    """Wilson bounds describe uncertainty, including the all-win and all-loss cases."""
    known = [r[key] for r in rows if type(r.get(key)) is bool]
    n, hits = len(known), sum(known)
    rate = low = high = None
    if n:
        rate = hits / n
        z = 1.96
        center = hits + z * z / 2
        radius = z * sqrt(hits * (1 - rate) + z * z / 4)
        low = max(0., (center - radius) / (n + z * z))
        high = min(1., (center + radius) / (n + z * z))
    return dict(samples=n, hits=hits, rate=rate, lower95=low, upper95=high, missing=len(rows) - n)


def _monitor(rows: list[Row], key: str) -> Row:
    """Compare adjacent disjoint periods, with an incomplete period never voting."""
    latest = rows[-WINDOW:]
    recent = _counts(latest, key)
    prior = _counts(rows[-2 * WINDOW:-WINDOW], key)
    status = trend = "insufficient"
    positive = sum((r["net_pnl"] for r in latest), Decimal(0)) > 0 if latest else None
    if recent["missing"]:
        status = "incomplete"
    elif recent["samples"] == WINDOW:
        if key in ("net_win", "realized_target") and not positive:
            status = "nonpositive_net"
        elif key == "realized_target":
            status = "tracking"  # The four-of-five benchmark is for the loggers only.
        elif recent["upper95"] < GOAL:
            status = "below_target"
        elif recent["lower95"] >= GOAL:
            status = "on_target"
        else:
            status = "uncertain"
        if prior["samples"] == WINDOW:
            trend = ("declining" if recent["upper95"] < prior["lower95"] else
                     "improving" if prior["upper95"] < recent["lower95"] else "inconclusive")
    result = dict(**_counts(rows, key), status=status, trend=trend, recent=recent, prior=prior)
    if key in ("net_win", "realized_target"):
        recent["net_positive"] = positive
    if key == "realized_target":
        result.update(net_wins=sum(r["net_win"] for r in rows),
                      positive_closes=sum(r["positive_close"] for r in rows))
    return result


def _group(rows: list[Row], key: str) -> Row:
    return {**_monitor(rows, key), "by_direction": {
        side: _monitor([row for row in rows if row["direction"] == side], key) for side in MAIN_SIDES}}


def _validated(row: Row) -> Row:
    """Accept only complete logger outcomes. An unconfirmed board is a separate missing label."""
    day = date.fromisoformat(row["day"])
    net = Decimal(str(row["net_pnl"]))
    if (day.isoformat() != row["day"] or row["direction"] not in MAIN_SIDES
            or row.get("promotion_eligible", True) is not True
            or row.get("strategy", STRATEGY_EPOCH) != STRATEGY_EPOCH or not isfinite(net)
            or not all(type(row[field]) is bool for field in ("win", "main", "realized_target"))
            or (net > 0 or row["realized_target"]) and not row["win"]):
        raise ValueError("ineligible settlement")
    r = dict(row, net_pnl=net, net_win=net > 0)
    r["positive_close"] = (not r["realized_target"] and r["net_win"] and valid_miss(r)
                           and r["closing_minute_fill"])
    if r["main"]:
        status = r.get("board_status")
        on_list, top3 = r.get("on_list"), r.get("top3")
        if not (status in (None, "graded") and type(on_list) is bool and type(top3) is bool
                and (not top3 or on_list)):
            r.update(on_list=None, top3=None,
                     board_status="pending" if status == "pending" else "unavailable")
    return r


def summarize_rows(rows: Iterable[Row], *, fee_per_share: Decimal = MODELED_FEE_PER_SHARE) -> Row:
    """Project settled logger_evidence rows. Each session votes once per metric.

    The first eligible close per tier is retained in ledger order. A missing
    board keeps its chronological place so delayed labels cannot cherry-pick
    the most recent measured sessions. No prices, identities or balances leave.
    """
    if not isfinite(fee_per_share) or fee_per_share < 0:
        raise ValueError("invalid modeled fee")
    first: dict[str, Row] = {}
    per_tier: dict[tuple[str, bool], Row] = {}
    excluded = duplicates = 0
    for row in rows:
        try:
            r = _validated(row)
        except (ArithmeticError, KeyError, ValueError, TypeError, AttributeError):
            excluded += 1
            continue
        day = r["day"]
        duplicates += int(day in first)
        first.setdefault(day, r)
        per_tier.setdefault((day, r["main"]), r)
    days = sorted(first)
    all_days = [first[d] for d in days]
    main = [per_tier[d, True] for d in days if (d, True) in per_tier]
    fallback = [per_tier[d, False] for d in days if (d, False) in per_tier]
    return dict(rules=RULES, logger_rules=LOGGER_RULES, promotion_eligible=False,
                through_session=days[-1] if days else None, modeled_fee_per_share=str(fee_per_share),
                window=WINDOW, benchmark=GOAL, excluded=excluded, duplicate_sessions=duplicates,
                pending_boards=sum(r.get("board_status") == "pending" for r in main),
                unavailable_boards=sum(r.get("board_status") == "unavailable" for r in main),
                metrics=dict(win_rate=_group(all_days, "win"), list=_group(main, "on_list"),
                             top3=_group(main, "top3"), fallback=_group(fallback, "net_win")),
                tiers=dict(main=_group(main, "realized_target"), fallback=_group(fallback, "realized_target")))


def _settled(trade: Row, results: dict[str, Row], tracked: set[str] | None, fee: Decimal) -> Row:
    opened = datetime.fromisoformat(trade["opened_at"])
    closed = datetime.fromisoformat(trade["closed_at"])
    if (trade.get("strategy") != STRATEGY_EPOCH or trade.get("promotion_eligible", True) is not True
            or not trade["entry_quantity"] == trade["exit_quantity"] > 0
            or opened.utcoffset() is None or closed.utcoffset() is None or opened > closed
            or trade["outcome"] not in ("win", "loss", "flat")
            or Decimal(trade["entry_notional"]) <= 0 or Decimal(trade["exit_notional"]) <= 0):
        raise ValueError("ineligible trade")
    day = trade_day(trade).isoformat()
    hit = realized_target(trade)
    row = dict(day=day, direction=trade["direction"], main=not trade.get("fallback"),
               win=trade["outcome"] == "win", net_pnl=net_pnl(trade, fee), realized_target=hit,
               **miss_inputs(trade, hit))
    if row["main"]:
        key = trade["trade_id"]
        result = results.get(key)
        if not trade.get("daily_peak") or (tracked is not None and key not in tracked):
            row["board_status"] = "unavailable"
        elif result is None:
            row["board_status"] = "pending"
        elif (result.get("status") == "graded" and result.get("day") == day
              and result.get("symbol") == trade["symbol"] and result.get("direction") == trade["direction"]
              and result.get("rank_rules", MOVER_RANK_RULES) == MOVER_RANK_RULES):
            row.update(board_status="graded", on_list=result["on_list"], top3=result["top3"])
        else:
            row["board_status"] = "unavailable"
    return row


def summarize_trades(trades: Iterable[Row], results: dict[str, Row], tracked: set[str] | None,
                     fee: Decimal = MODELED_FEE_PER_SHARE) -> Row:
    """Only the immutable settled ledger and grades are inputs, never a cached summary."""
    rows = []
    for trade in trades:
        try:
            rows.append(_settled(trade, results, tracked, fee))
        except (ArithmeticError, KeyError, ValueError, TypeError, AttributeError, RuntimeError, OSError):
            rows.append({})  # Report old/incomplete records as excluded. Do not block settlement.
    return summarize_rows(rows, fee_per_share=fee)


def compact(snapshot: Row) -> Row:
    """Small projection for operator logs, omitting details already present in reports."""
    result = {k: snapshot[k] for k in ("rules", "promotion_eligible", "through_session", "modeled_fee_per_share",
                                      "pending_boards", "unavailable_boards", "excluded", "duplicate_sessions")}
    for group in ("metrics", "tiers"):
        result[group] = {
            name: dict(hits=v["hits"], samples=v["samples"], recent_hits=v["recent"]["hits"],
                       recent_samples=v["recent"]["samples"], status=v["status"], trend=v["trend"])
            for name, v in snapshot[group].items()}
    return result
