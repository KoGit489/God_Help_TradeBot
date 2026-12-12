"""Use the live logger's cohorts and final-board grader, never final ranks as entry features."""

import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any, TypeGuard

from .schedule import EASTERN
from .topmovers import MoverListArchive, grade_trade, trade_day

LOGGER_RULES = "three-loggers-four-of-five-v1"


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


def logger_evidence(trades: list[dict[str, Any]], archive: MoverListArchive) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    for trade in trades:
        day = trade_day(trade)
        main = not trade.get("fallback", False)
        lists = archive.load(day) if main else None
        grade = grade_trade(trade, lists) if lists is not None else {}
        rows.append({"day": day.isoformat(), "symbol": trade["symbol"], "direction": trade["direction"],
                     "main": main, "win": trade["outcome"] == "win",
                     "on_list": grade.get("on_list"), "top3": grade.get("top3")})
    return {"rules": LOGGER_RULES, "rows": rows, **summarize(rows)}


def live_logger_evidence(trades: list[dict[str, Any]], results: dict[str, Any]) -> dict[str, Any]:
    rows: list[dict[str, Any]] = [{"day": trade_day(trade).isoformat(), "symbol": trade["symbol"], "direction": trade["direction"],
             "main": not trade.get("fallback", False), "win": trade["outcome"] == "win",
             "on_list": results.get(trade["trade_id"], {}).get("on_list"),
             "top3": results.get(trade["trade_id"], {}).get("top3")} for trade in trades]
    return {"rules": LOGGER_RULES, "rows": rows, **summarize(rows)}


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
        return (evidence["rules"] == LOGGER_RULES
                and all(type(row["main"]) is bool and type(row["win"]) is bool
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
    if len(left["rows"]) != baseline["trades"] or len(right["rows"]) != candidate["trades"]:
        return False
    for name in ("win_rate", "list", "top3"):
        before, after = left["metrics"][name], right["metrics"][name]
        if before["samples"] < 5 or after["samples"] < before["samples"] or after["rate"] < before["rate"]:
            return False
    return True
