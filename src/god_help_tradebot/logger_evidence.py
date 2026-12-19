"""Use the live logger's cohorts and start-price grader, never final ranks as entry features."""

import hashlib
import json
import math
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeGuard

from .config import STRATEGY_EPOCH
from .exits import FALLBACK_STOP, FALLBACK_TARGET
from .schedule import EASTERN
from .target_objective import miss_inputs
from .topmovers import MoverListArchive, grade_trade, trade_day

LOGGER_RULES = "four-loggers-net-fallback-v5"
MODELED_FEE_PER_SHARE = Decimal("0.005")
MAIN_SIDES = ("long", "short")


def board_fingerprint(data: Path, day: str) -> str:
    path = data / "top_movers" / f"{day}.json"
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "missing"


def available_board(archive: MoverListArchive, day: date, when: datetime) -> dict[str, list[dict[str, Any]]] | None:
    path = archive.path(day)
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        captured = datetime.fromisoformat(payload["captured_at"])
        if captured.tzinfo is None or captured > when:
            return None
    except (ValueError, KeyError, TypeError):
        return None
    return archive.load(day)


def review_closed_days(ledger: Any, archive: MoverListArchive, when: datetime) -> None:
    for trade in ledger.top_mover_pending():
        day = trade_day(trade)
        if day >= when.astimezone(EASTERN).date():
            continue
        lists = available_board(archive, day, when)
        if lists is not None:
            ledger.record_top_mover(trade, grade_trade(trade, lists), when)


def realized_target(trade: dict[str, Any]) -> bool:
    """Compare the entire closed position before fees, including any shares closed at market."""
    opened, closed = Decimal(trade["entry_notional"]), Decimal(trade["exit_notional"])
    if not (opened > 0 and closed > 0 and trade["entry_quantity"] == trade["exit_quantity"]):
        return False
    target = FALLBACK_TARGET if trade.get("fallback") else Decimal("0.30")
    if trade["direction"] == "short":
        return closed <= opened * (1 - target)
    return trade["direction"] == "long" and closed >= opened * (1 + target)


def net_pnl(trade: dict[str, Any], fee_per_share: Decimal = MODELED_FEE_PER_SHARE) -> Decimal:
    fees = fee_per_share * (trade["entry_quantity"] + trade["exit_quantity"])
    return Decimal(trade["realized_pnl_usd"]) - fees


def trade_diagnostic(trade: dict[str, Any]) -> dict[str, Any]:
    """Attribute a settled result to observed entry and exit facts, including fee and fill shortfalls."""
    opened = Decimal(trade["entry_notional"])
    gross = Decimal(trade["exit_notional"]) - opened
    if trade["direction"] == "short":
        gross = -gross
    net = net_pnl(trade)
    trigger = trade.get("exit_trigger") or "unknown"
    hit = realized_target(trade)
    stop = FALLBACK_STOP if trade.get("fallback") else Decimal("0.10")
    return {"profile": trade.get("entry_profile") or "unknown", "direction": trade["direction"],
            "exit_trigger": trigger, "outcome": trade["outcome"],
            "gross_return_pct": float(gross * 100 / opened) if opened else None,
            "modeled_fee_per_share": str(MODELED_FEE_PER_SHARE), "net_pnl_usd": str(net),
            "net_win": net > 0, "fees_erased_win": gross > 0 and net <= 0,
            "realized_target": hit, "target_fill_shortfall": trigger == "take_profit_order" and not hit,
            "loss_beyond_stop": gross < -(opened * stop)}


def main_outcomes(trade: dict[str, Any], fee_per_share: Decimal) -> dict[str, Any]:
    from .monitor import FORCED_EXIT_TRIGGERS
    hit = realized_target(trade)
    return {"target": trade.get("exit_trigger") == "take_profit_order",
            "realized_target": hit, **miss_inputs(trade, hit),
            "stopped": trade.get("exit_trigger") in FORCED_EXIT_TRIGGERS,
            "net_pnl": float(net_pnl(trade, fee_per_share))}


def fallback_outcomes(trade: dict[str, Any], fee_per_share: Decimal = MODELED_FEE_PER_SHARE) -> dict[str, Any]:
    hit = realized_target(trade)
    return {"net_pnl": float(net_pnl(trade, fee_per_share)), "realized_target": hit, **miss_inputs(trade, hit),
            "profile": trade.get("entry_profile") or "unknown", "exit_trigger": trade.get("exit_trigger") or "unknown"}


def fallback_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Count net winners and sum in decimal so a breakeven batch cannot pass by rounding."""
    cohort = [row for row in rows if not row["main"]]

    def totals(group: list[dict[str, Any]]) -> dict[str, Any]:
        amounts = [Decimal(str(row["net_pnl"])) for row in group]
        n, hits = len(group), sum(value > 0 for value in amounts)
        net = sum(amounts, Decimal(0))
        targets = sum(row.get("realized_target") is True for row in group)
        return {"samples": n, "hits": hits, "rate": hits / n if n else None,
                "net_pnl": float(net), "expectancy": float(net / n) if n else None,
                "realized_targets": targets, "realized_target_rate": targets / n if n else None,
                "target_exits": sum(row.get("exit_trigger") == "take_profit_order" for row in group)}

    batches = [totals(cohort[index:index + 5]) for index in range(0, len(cohort) - 4, 5)]
    metric = {**totals(cohort), "batch_hits": [batch["hits"] for batch in batches],
              "batch_net": [batch["net_pnl"] for batch in batches]}
    for field in ("direction", "profile", "exit_trigger"):
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in cohort:
            groups.setdefault(row.get(field) or "unknown", []).append(row)
        metric[f"by_{field}"] = {name: totals(group) for name, group in groups.items()}
    return metric


def fallback_passed(metric: dict[str, Any]) -> bool:
    return (metric["samples"] >= 5 and metric["rate"] >= 0.8 and metric["expectancy"] > 0
            and all(hits >= 4 for hits in metric["batch_hits"]) and all(net > 0 for net in metric["batch_net"]))


def main_by_side(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Use null rates for missing cohorts so an unobserved side cannot look like a zero-hit trial."""
    result = {}
    for side in MAIN_SIDES:
        group = [row for row in rows if row["main"] and row["direction"] == side]
        n = len(group)
        triggers = sum(row["target"] for row in group)
        realized = sum(row["realized_target"] for row in group)
        result[side] = {"trades": n, "target_exits": triggers, "target_rate": triggers / n if n else None,
                        "realized_targets": realized, "realized_target_rate": realized / n if n else None,
                        "stop_exits": sum(row["stopped"] for row in group),
                        "net_pnl": sum(row["net_pnl"] for row in group)}
    return result


def _evidence(trades: list[dict[str, Any]], rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Keep a diagnostic trade's exclusion when projecting it into the four logger metrics."""
    result = {"rules": LOGGER_RULES, "rows": rows, **summarize(rows)}
    if any(trade.get("promotion_eligible", True) is not True or trade.get("strategy") != STRATEGY_EPOCH
           for trade in trades):
        result["promotion_eligible"] = False
    return result


def logger_evidence(trades: list[dict[str, Any]], archive: MoverListArchive,
                    fee_per_share: Decimal = MODELED_FEE_PER_SHARE) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for trade in trades:
        day = trade_day(trade)
        main = not trade.get("fallback", False)
        lists = archive.load(day) if main else None
        grade = grade_trade(trade, lists) if lists is not None else {}
        rows.append({"day": day.isoformat(), "symbol": trade["symbol"], "direction": trade["direction"],
                     "main": main, "win": trade["outcome"] == "win",
                     "on_list": grade.get("on_list"), "top3": grade.get("top3"),
                     **(main_outcomes(trade, fee_per_share) if main else fallback_outcomes(trade, fee_per_share))})
    return _evidence(trades, rows)


def live_logger_evidence(trades: list[dict[str, Any]], results: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = [{"day": trade_day(trade).isoformat(), "symbol": trade["symbol"], "direction": trade["direction"],
             "main": not trade.get("fallback", False), "win": trade["outcome"] == "win",
             "on_list": None if trade.get("fallback") else results.get(trade["trade_id"], {}).get("on_list"),
             "top3": None if trade.get("fallback") else results.get(trade["trade_id"], {}).get("top3"),
             **(fallback_outcomes(trade) if trade.get("fallback") else {})} for trade in trades]
    return _evidence(trades, rows)


def summarize(rows: list[dict[str, Any]]) -> dict[str, Any]:
    main = [row for row in rows if row["main"]]
    missing = sum(row.get("on_list") is None or row.get("top3") is None for row in main)
    metrics = {}
    for name, cohort, key in (("win_rate", rows, "win"), ("list", main, "on_list"), ("top3", main, "top3")):
        known = [row[key] for row in cohort if type(row.get(key)) is bool]
        batches = [sum(known[index:index + 5]) for index in range(0, len(known) - 4, 5)]
        metrics[name] = {"samples": len(known), "hits": sum(known),
                         "rate": sum(known) / len(known) if known else None, "batch_hits": batches}
    metrics["fallback"] = fallback_metrics(rows)
    return {"missing_boards": missing, "metrics": metrics}


def valid_evidence(evidence: Any) -> TypeGuard[dict[str, Any]]:
    try:
        raw = evidence["rows"]
        if not isinstance(raw, list):
            return False
        rows: list[dict[str, Any]] = evidence["rows"]
        return (evidence["rules"] == LOGGER_RULES and evidence.get("promotion_eligible", True) is True
                and len({row["day"] for row in rows}) == len(rows)
                and all(isinstance(row, dict) and row.get("promotion_eligible", True) is True
                        and type(row["main"]) is bool and type(row["win"]) is bool
                        and row["direction"] in ("long", "short")
                        and (row["main"] or (row.get("on_list") is None and row.get("top3") is None
                            and type(row["net_pnl"]) in (int, float) and math.isfinite(row["net_pnl"])
                            and (row["net_pnl"] <= 0 or row["win"])
                            and type(row["realized_target"]) is bool and (not row["realized_target"] or row["win"])
                            and isinstance(row["profile"], str) and isinstance(row["exit_trigger"], str)))
                        and type(row.get("on_list")) in (bool, type(None))
                        and type(row.get("top3")) in (bool, type(None))
                        and not (row.get("top3") is True and row.get("on_list") is not True) for row in rows)
                and {key: evidence[key] for key in ("missing_boards", "metrics")} == summarize(rows))
    except (KeyError, TypeError, OverflowError):
        return False


def logger_targets(evidence: Any, *, pool_fallback: bool = False) -> TypeGuard[dict[str, Any]]:
    """Short replay segments contribute to one out-of-sample fallback test across disjoint periods."""
    if not valid_evidence(evidence) or evidence["missing_boards"]:
        return False
    metrics = evidence["metrics"]
    fallback = metrics["fallback"]
    if not (pool_fallback and fallback["samples"] < 5) and not fallback_passed(fallback):
        return False
    return all(metrics[name]["samples"] >= 5 and metrics[name]["rate"] >= 0.8
               and all(hits >= 4 for hits in metrics[name]["batch_hits"]) for name in ("win_rate", "list", "top3"))


def logger_comparison(baseline: dict[str, Any], candidate: dict[str, Any]) -> bool:
    left, right = baseline.get("logger_evidence"), candidate.get("logger_evidence")
    if not valid_evidence(left) or not logger_targets(right, pool_fallback=True) or left["missing_boards"]:
        return False
    for result, evidence in ((baseline, left), (candidate, right)):
        if (result.get("promotion_eligible", True) is not True or len(evidence["rows"]) != result["trades"]
                or result.get("win_rate") != evidence["metrics"]["win_rate"]["rate"]):
            return False
    for name in ("win_rate", "list", "top3"):
        before, after = left["metrics"][name], right["metrics"][name]
        if before["samples"] < 5 or after["samples"] < before["samples"] or after["rate"] < before["rate"]:
            return False
    before, after = left["metrics"]["fallback"], right["metrics"]["fallback"]
    # Additional main picks can replace fallback entries. The total and main counts still cannot fall.
    return (min(before["samples"], after["samples"]) < 5
            or (after["rate"] >= before["rate"] and after["expectancy"] >= before["expectancy"]))
