"""Use the live logger's cohorts and start-price grader, never final ranks as entry features."""

import hashlib
import json
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, TypeGuard

from .schedule import EASTERN
from .topmovers import MoverListArchive, grade_trade, trade_day

LOGGER_RULES = "three-loggers-four-of-five-v3"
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
    if trade["direction"] == "short":
        return closed <= opened * Decimal("0.70")
    return trade["direction"] == "long" and closed >= opened * Decimal("1.30")


def main_outcomes(trade: dict[str, Any], fee_per_share: Decimal) -> dict[str, Any]:
    from .monitor import FORCED_EXIT_TRIGGERS
    fees = fee_per_share * (trade["entry_quantity"] + trade["exit_quantity"])
    return {"target": trade.get("exit_trigger") == "take_profit_order",
            "realized_target": realized_target(trade),
            "stopped": trade.get("exit_trigger") in FORCED_EXIT_TRIGGERS,
            "net_pnl": float(Decimal(trade["realized_pnl_usd"]) - fees)}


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
    """Keep a diagnostic trade's exclusion when projecting it into the three logger metrics."""
    result = {"rules": LOGGER_RULES, "rows": rows, **summarize(rows)}
    if any(trade.get("promotion_eligible", True) is not True for trade in trades):
        result["promotion_eligible"] = False
    return result


def logger_evidence(trades: list[dict[str, Any]], archive: MoverListArchive,
                    fee_per_share: Decimal = Decimal("0")) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for trade in trades:
        day = trade_day(trade)
        main = not trade.get("fallback", False)
        lists = archive.load(day) if main else None
        grade = grade_trade(trade, lists) if lists is not None else {}
        rows.append({"day": day.isoformat(), "symbol": trade["symbol"], "direction": trade["direction"],
                     "main": main, "win": trade["outcome"] == "win",
                     "on_list": grade.get("on_list"), "top3": grade.get("top3"),
                     **(main_outcomes(trade, fee_per_share) if main else {})})
    return _evidence(trades, rows)


def live_logger_evidence(trades: list[dict[str, Any]], results: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = [{"day": trade_day(trade).isoformat(), "symbol": trade["symbol"], "direction": trade["direction"],
             "main": not trade.get("fallback", False), "win": trade["outcome"] == "win",
             "on_list": results.get(trade["trade_id"], {}).get("on_list"),
             "top3": results.get(trade["trade_id"], {}).get("top3")} for trade in trades]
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
    return {"missing_boards": missing, "metrics": metrics}


def valid_evidence(evidence: Any) -> TypeGuard[dict[str, Any]]:
    try:
        raw = evidence["rows"]
        if not isinstance(raw, list):
            return False
        rows: list[dict[str, Any]] = evidence["rows"]
        return (evidence["rules"] == LOGGER_RULES and evidence.get("promotion_eligible", True) is True
                and all(isinstance(row, dict) and row.get("promotion_eligible", True) is True
                        and type(row["main"]) is bool and type(row["win"]) is bool
                        and row["direction"] in ("long", "short")
                        and type(row.get("on_list")) in (bool, type(None))
                        and type(row.get("top3")) in (bool, type(None))
                        and not (row.get("top3") is True and row.get("on_list") is not True) for row in rows)
                and {key: evidence[key] for key in ("missing_boards", "metrics")} == summarize(rows))
    except (KeyError, TypeError):
        return False


def logger_targets(evidence: Any) -> TypeGuard[dict[str, Any]]:
    if not valid_evidence(evidence) or evidence["missing_boards"]:
        return False
    return all(metric["samples"] >= 5 and metric["rate"] >= 0.8
               and all(hits >= 4 for hits in metric["batch_hits"]) for metric in evidence["metrics"].values())


def logger_comparison(baseline: dict[str, Any], candidate: dict[str, Any]) -> bool:
    left, right = baseline.get("logger_evidence"), candidate.get("logger_evidence")
    if not valid_evidence(left) or not logger_targets(right) or left["missing_boards"]:
        return False
    for result, evidence in ((baseline, left), (candidate, right)):
        if (result.get("promotion_eligible", True) is not True or len(evidence["rows"]) != result["trades"]
                or result.get("win_rate") != evidence["metrics"]["win_rate"]["rate"]):
            return False
    for name in ("win_rate", "list", "top3"):
        before, after = left["metrics"][name], right["metrics"][name]
        if before["samples"] < 5 or after["samples"] < before["samples"] or after["rate"] < before["rate"]:
            return False
    return True
