"""Persistent storage for monitoring state.

Exit plans are saved to a JSON file so a bot restart never leaves an open
position unmanaged. The store is a thin, atomic-write JSON file — no database
required for a single-machine bot.
"""

from __future__ import annotations

import json
import logging
import os
import time
import uuid
from copy import deepcopy
from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .config import EARLIER_EPOCHS, STRATEGY_EPOCH, BotConfig
from .logger_evidence import (LOGGER_RULES, MODELED_FEE_PER_SHARE, fallback_metrics, fallback_outcomes, fallback_passed,
                              net_pnl, realized_target, trade_diagnostic)
from .monitor import ExitPlan
from .execution_guard import append_event, sync_directory
from .paper import PaperOrder, Position
from .peak import SENSITIVITY_LIMIT, PeakParams
from .risk import MAX_ORDER_QUANTITY
from .rolling_reviews import summarize_trades
from .schedule import EASTERN, get_trading_session
from .topmovers import trade_day

DEFAULT_STATE_FILE = Path("bot_state.json")
# Pauses caused only by exhausted gate tightening; a fresh strategy epoch resets the gates they describe.
LIMIT_PAUSE_REASONS = (
    "Four-of-five trade target missed at all tightening limits",
    "Loss refinement reached all tightening limits; manual review required",
)
PEAK_TIMINGS = ("peak", "early", "late", "unknown")


def replace_state_file(temp: Path, target: Path) -> None:
    """Retry only the atomic replacement on a transient Windows lock, never the operation that produced it."""
    for delay in (0.01, 0.03, 0.06):
        try:
            temp.replace(target)
            return
        except PermissionError as error:
            if getattr(error, "winerror", None) not in (5, 32):
                raise
            time.sleep(delay)
    temp.replace(target)


def _publish(path: Path, content: str) -> None:
    """Commit a full generation before permitting the corresponding broker operation."""
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())
    replace_state_file(temp, path)
    sync_directory(path.parent)


def peak_allowed_percent(extreme: Decimal, high: Decimal, low: Decimal, tolerance: float, range_fraction: float) -> Decimal:
    """How far (percent of the extreme) an exit may sit from the post-entry high/low and still count as the peak.

    The wider of a fixed band and a share of the post-entry high-low range. The live grader and the
    strategy lab both call this, so the lab tunes against exactly the rule the bot is judged by.
    """
    return max(Decimal(str(tolerance)), Decimal(str(range_fraction)) * (high - low) / extreme * 100)


def _sensitivity_step(results: list[dict[str, Any]]) -> int:
    """Direction and size of the sensitivity change after a missed batch.

    Misses on the late side (the extreme had passed before we sold) call for earlier exits (+); misses on the
    early side (price kept going after we left) call for later exits (-). A tie is broken by how much price
    each side left on the table, and a batch with no timing evidence changes nothing.
    """
    late = [result for result in results if not result["win"] and result.get("timing") == "late"]
    early = [result for result in results if not result["win"] and result.get("timing") == "early"]
    lean = len(late) - len(early)
    if lean == 0:
        gap = (sum((Decimal(str(result.get("distance_percent", "0"))) for result in late), Decimal("0"))
               - sum((Decimal(str(result.get("distance_percent", "0"))) for result in early), Decimal("0")))
        return 0 if gap == 0 else 1 if gap > 0 else -1
    return (2 if abs(lean) >= 3 else 1) * (1 if lean > 0 else -1)


class StateStore:
    """Load and save ExitPlans to a JSON file with atomic writes."""

    def __init__(self, path: str | Path = DEFAULT_STATE_FILE) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, ExitPlan]:
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}
        plans = data.get("exit_plans", {})
        for record in plans.values():
            if isinstance(record, dict) and record.get("trailing_active"):
                extreme = Decimal(str(record.get("trailing_extreme")))
                stop = Decimal(str(record.get("stop_price")))
                if not extreme.is_finite() or extreme <= 0 or not stop.is_finite() or stop <= 0:
                    raise ValueError("invalid persisted trailing protection; refusing to reset its stop")
        return {
            symbol: ExitPlan(
                symbol=symbol,
                quantity=int(record["quantity"]),
                target_price=Decimal(str(record["target_price"])),
                stop_price=Decimal(str(record["stop_price"])),
                direction=record.get(
                    "direction",
                    "short" if Decimal(str(record["target_price"])) < Decimal(str(record["stop_price"])) else "long",
                ),
                liquidation_requested=bool(record.get("liquidation_requested", False)),
                exit_trigger=record.get("exit_trigger"),
                exit_requested_at=record.get("exit_requested_at"),
                opened_day=record.get("opened_day"),
                overnight_hold=record.get("overnight_hold") is True,
                trailing_active=record.get("trailing_active") is True,
                trailing_extreme=Decimal(record["trailing_extreme"]) if record.get("trailing_extreme") is not None else None,
            )
            for symbol, record in plans.items()
            if isinstance(record, dict)
        }

    def save(self, plans: dict[str, ExitPlan]) -> None:
        payload = {
            "exit_plans": {
                symbol: {
                    "quantity": plan.quantity,
                    "target_price": str(plan.target_price),
                    "stop_price": str(plan.stop_price),
                    "direction": plan.direction,
                    "liquidation_requested": plan.liquidation_requested,
                    "exit_trigger": plan.exit_trigger,
                    "exit_requested_at": plan.exit_requested_at,
                    "opened_day": plan.opened_day,
                    "overnight_hold": plan.overnight_hold,
                    "trailing_active": plan.trailing_active,
                    "trailing_extreme": str(plan.trailing_extreme) if plan.trailing_extreme is not None else None,
                }
                for symbol, plan in plans.items()
            }
        }
        content = json.dumps(payload, indent=2)
        if not self.path.exists() or self.path.read_text(encoding="utf-8") != content:
            _publish(self.path, content)

    def clear(self, symbol: str, plans: dict[str, ExitPlan]) -> None:
        """Drop one symbol's plan and persist the rest."""
        plans.pop(symbol, None)
        self.save(plans)


def _epoch_trades(trades: list[dict[str, Any]], section: dict[str, Any], *, start: int = 0) -> list[dict[str, Any]]:
    offset = section["trade_offset"]
    carried = set(section.get("carried_trade_ids", []))
    return [trade for trade in trades[start:offset] if trade["trade_id"] in carried] + trades[max(offset, start):]


def _validate_allocation_metadata(record: dict[str, Any]) -> None:
    # Optional on older ledgers and deliberately redacted from replay seeds.
    if "allocation_budget_usd" in record:
        budget = Decimal(str(record["allocation_budget_usd"]))
        if not budget.is_finite() or budget <= 0:
            raise ValueError("invalid starting buying power")
    if "entry_chunks" in record and (type(record["entry_chunks"]) is not int
                                     or not 1 <= record["entry_chunks"] <= record["entry_quantity"]):
        raise ValueError("invalid filled entry count")
    if "allocation_stop_reason" in record and (not isinstance(record["allocation_stop_reason"], str)
                                               or not record["allocation_stop_reason"].strip()):
        raise ValueError("invalid allocation stop reason")


def _valid_protection_price(order: dict[str, Any]) -> bool:
    """A protective record is a stop (plain or a bracket's stop-loss leg) or a bracket's take-profit limit."""
    take_profit = order.get("leg") == "take_profit"
    if order.get("order_type") != ("LIMIT" if take_profit else "STOP"):
        return False
    try:
        price = Decimal(str(order.get("limit_price" if take_profit else "stop_price")))
    except ArithmeticError:
        return False
    return price.is_finite() and price > 0


def _validate_carried_trades(section: dict[str, Any], trades: list[dict[str, Any]]) -> None:
    carried = section.get("carried_trade_ids", [])
    if (not isinstance(carried, list) or any(not isinstance(key, str) for key in carried)
            or len(set(carried)) != len(carried)
            or not set(carried) <= {trade["trade_id"] for trade in trades[:section["trade_offset"]]}):
        raise ValueError("invalid carried review trade IDs")


def _validate_top_movers(section: Any, trades: list[dict[str, Any]]) -> None:
    """Strictly check the persistent Top Gainer/Loser review section."""
    if not isinstance(section, dict) or type(section.get("trade_offset")) is not int \
            or not 0 <= section["trade_offset"] <= len(trades):
        raise ValueError("invalid top mover epoch")
    results = section.get("results")
    if not isinstance(results, dict):
        raise ValueError("invalid top mover results")
    _validate_carried_trades(section, trades)
    eligible = {trade["trade_id"] for trade in _epoch_trades(trades, section)
                if trade.get("daily_peak") and not trade.get("fallback")}
    if not set(results) <= eligible:
        raise ValueError("invalid top mover trade IDs")
    graded = 0
    for result in results.values():
        if not isinstance(result, dict) or result.get("status") not in ("graded", "unavailable", "not_applicable"):
            raise ValueError("invalid top mover result")
        if result["status"] == "graded":
            graded += 1
            if type(result.get("on_list")) is not bool or type(result.get("top3")) is not bool \
                    or (result["top3"] and not result["on_list"]):
                raise ValueError("invalid top mover placement")
    for kind in ("list", "top3"):
        history = section.get(kind)
        if not isinstance(history, list) or any(
            not isinstance(review, dict) or type(review.get("wins")) is not int
            or not 0 <= review["wins"] <= 5 or review.get("through_trade") != (index + 1) * 5
            for index, review in enumerate(history)
        ) or len(history) * 5 > graded:
            raise ValueError("invalid top mover review history")
    floor = section.get("research_floor")
    if not isinstance(floor, dict) or set(floor) != {"list", "top3"} or any(
        type(value) is not int or not 0 <= value <= 4 for value in floor.values()
    ) or not isinstance(section.get("floor_history"), list):
        raise ValueError("invalid top mover research floor")


class EquityPerformanceStore:
    def __init__(self, path: str | Path, account_id: str) -> None:
        self.path = Path(path)
        self._rolling_dirty = False
        self.data = {
            "version": 1, "account_id": account_id, "trades": [], "reviews": [],
            "active": {}, "orders": {}, "fills": {}, "adaptive": {},
            "reviewed_count": 0, "paused": False, "take_profit_sessions": {},
            "fallback_reviews": [],
            "profit_reserve_usd": "0.00", "review_archives": [], "daily_reviews": None,
            "allocation": None, "fallback_scan_day": None,
            "execution_refinements": {"active": None, "history": [], "rejected": []},
            "loss_adaptive": {}, "loss_refinement_history": [],
            "top_movers": None,
        }
        if self.path.exists():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if not isinstance(loaded, dict) or loaded.get("account_id") != account_id:
                    raise ValueError("account mismatch")
                for key in ("trades", "reviews"):
                    if not isinstance(loaded.get(key), list) or any(not isinstance(item, dict) for item in loaded[key]):
                        raise ValueError("invalid ledger")
                for key in ("active", "orders", "fills", "adaptive"):
                    if not isinstance(loaded.get(key), dict):
                        raise ValueError("invalid ledger")
                self.data.update(loaded)
                for order in self.data["orders"].values():
                    pending = order.get("pending_stop_price")
                    if pending is not None:
                        price = Decimal(str(pending))
                        confirmed = Decimal(str(order.get("stop_price")))
                        if (order.get("order_type") != "STOP" or not price.is_finite() or price <= 0
                                or not confirmed.is_finite() or confirmed <= 0
                                or (price > confirmed if order["side"] == "BUY" else price < confirmed)):
                            raise ValueError("invalid pending protective stop modification")
                for trade in self.data["active"].values():
                    trail = trade.get("trailing")
                    if trail is not None and (
                        not isinstance(trail, dict) or set(trail) != {"extreme", "stop"} or any(
                            not Decimal(str(value)).is_finite() or Decimal(str(value)) <= 0 for value in trail.values())
                    ):
                        raise ValueError("invalid persisted trailing protection")
                scan_day = self.data["fallback_scan_day"]
                if scan_day is not None and date.fromisoformat(scan_day).isoformat() != scan_day:
                    raise ValueError("invalid fallback session date")
                refinements = self.data["execution_refinements"]
                if not isinstance(refinements, dict) or not isinstance(refinements.get("history"), list) or not isinstance(refinements.get("rejected"), list):
                    raise ValueError("invalid execution refinement history")
                active_refinement = refinements.get("active")
                if active_refinement is not None:
                    from .research import valid_parameters
                    for group in ("parameters", "previous"):
                        values = active_refinement[group]
                        if not valid_parameters(values):
                            raise ValueError("execution refinement exceeds approved bounds")
                    if type(active_refinement["through_trade"]) is not int or not 0 <= active_refinement["through_trade"] <= len(loaded["trades"]):
                        raise ValueError("invalid refinement observation offset")
                    drawdown = Decimal(str(active_refinement["baseline_drawdown"]))
                    if not drawdown.is_finite() or not 0 <= drawdown <= 1:
                        raise ValueError("invalid rollback threshold")
                allocation = self.data["allocation"]
                if allocation is not None:
                    if not isinstance(allocation, dict) or allocation.get("side") not in ("BUY", "SHORT") or not allocation.get("symbol") or not allocation.get("key"):
                        raise ValueError("invalid allocation")
                    if type(allocation.get("quantity")) is not int or not 1 <= allocation["quantity"] <= MAX_ORDER_QUANTITY:
                        raise ValueError("invalid allocation quantity")
                    if "chunk_limit" in allocation and (type(allocation["chunk_limit"]) is not int
                                                        or not 1 <= allocation["chunk_limit"] <= MAX_ORDER_QUANTITY):
                        raise ValueError("invalid allocation chunk limit")
                    if type(allocation.get("entry_reduced", False)) is not bool or (
                        allocation.get("entry_reduced") and (
                            allocation.get("chunk_limit", MAX_ORDER_QUANTITY) > MAX_ORDER_QUANTITY // 2
                            or not allocation.get("started_at"))
                    ):
                        raise ValueError("invalid allocation share-limit reduction")
                    if "last_depth_at" in allocation and datetime.fromisoformat(allocation["last_depth_at"]).utcoffset() is None:
                        raise ValueError("undated allocation book")
                    if "fallback_anchor" in allocation:
                        anchor = Decimal(str(allocation["fallback_anchor"]))
                        if not allocation.get("fallback") or not anchor.is_finite() or anchor <= 0:
                            raise ValueError("invalid fallback price boundary")
                    budget = Decimal(str(allocation["budget"]))
                    if not budget.is_finite() or budget <= 0:
                        raise ValueError("invalid allocation budget")
                sessions = self.data["take_profit_sessions"]
                if not isinstance(sessions, dict) or any(
                    datetime.fromisoformat(day).date().isoformat() != day
                    or (result is not None and not isinstance(result, bool))
                    for day, result in sessions.items()
                ):
                    raise ValueError("invalid take-profit sessions")
                if loaded.get("version") != 1 or not isinstance(self.data["paused"], bool):
                    raise ValueError("invalid ledger version or pause flag")
                if any(trade.get("outcome") not in ("win", "loss", "flat") for trade in loaded["trades"]):
                    raise ValueError("invalid trade outcome")
                allowed = {"min_relative_volume", "min_signals_present", "max_spread_percent", "min_confirmation_score"}
                for gates in (loaded["adaptive"], self.data["loss_adaptive"]):
                    if not isinstance(gates, dict) or not set(gates) <= allowed or any(
                        not isinstance(value, (int, float)) or not Decimal(str(value)).is_finite() or value <= 0
                        for value in gates.values()
                    ):
                        raise ValueError("invalid adaptive gates")
                if not isinstance(self.data["loss_refinement_history"], list):
                    raise ValueError("invalid loss refinement history")
                for order in loaded["orders"].values():
                    if not isinstance(order, dict) or order["role"] not in ("ENTRY", "EXIT", "PROTECTION") or order["side"] not in ("BUY", "SELL", "SHORT") or not isinstance(order["quantity"], int) or order["quantity"] <= 0 or not order["symbol"]:
                        raise ValueError("invalid tracked order")
                    if order["role"] == "ENTRY":
                        _validate_allocation_metadata(order)
                    if order["role"] == "PROTECTION" and (
                        order["side"] == "SHORT"
                        or order.get("trading_session") != "CORE" or order.get("time_in_force") != "GTC"
                        or not _valid_protection_price(order)
                        or order.get("leg") not in (None, "take_profit", "stop_loss")
                        or (order.get("leg") is not None and not isinstance(order.get("combo_id"), str))
                    ):
                        raise ValueError("invalid protective stop")
                for trade in list(loaded["active"].values()) + loaded["trades"]:
                    if not isinstance(trade, dict) or trade["direction"] not in ("long", "short"):
                        raise ValueError("invalid trade")
                    if any(name in trade and type(trade[name]) is not bool for name in ("fallback", "daily_peak", "overnight_hold")):
                        raise ValueError("invalid strategy attribution")
                    if not isinstance(trade["entry_quantity"], int) or not isinstance(trade["exit_quantity"], int) or not 0 <= trade["exit_quantity"] <= trade["entry_quantity"] or trade["entry_quantity"] <= 0:
                        raise ValueError("invalid trade quantities")
                    _validate_allocation_metadata(trade)
                    if any(not Decimal(str(trade[field])).is_finite() or Decimal(str(trade[field])) < 0 for field in ("entry_notional", "exit_notional")):
                        raise ValueError("invalid execution amounts")
                for fill in loaded["fills"].values():
                    if not isinstance(fill, dict) or not isinstance(fill["quantity"], int) or fill["quantity"] < 0 or not Decimal(str(fill["notional"])).is_finite() or Decimal(str(fill["notional"])) < 0:
                        raise ValueError("invalid fill checkpoint")
                if not isinstance(self.data["reviewed_count"], int) or not 0 <= self.data["reviewed_count"] <= len(self.data["trades"]):
                    raise ValueError("invalid review count")
                reserve = Decimal(str(self.data["profit_reserve_usd"]))
                if not reserve.is_finite() or reserve < 0:
                    raise ValueError("invalid profit reserve")
                if not isinstance(self.data["review_archives"], list) or any(not isinstance(item, dict) for item in self.data["review_archives"]):
                    raise ValueError("invalid review archives")
                daily = self.data["daily_reviews"]
                if daily is not None:
                    if not isinstance(daily, dict) or type(daily.get("trade_offset")) is not int or not 0 <= daily["trade_offset"] <= len(loaded["trades"]):
                        raise ValueError("invalid daily review epoch")
                    _validate_carried_trades(daily, loaded["trades"])
                    if "peak_results" in daily and not isinstance(daily["peak_results"], dict):
                        raise ValueError("invalid peak results")
                    eligible_ids = {trade["trade_id"] for trade in loaded["trades"][daily["trade_offset"]:] + list(loaded["active"].values()) if trade.get("daily_peak")}
                    if not set(daily.get("peak_results", {})) <= eligible_ids:
                        raise ValueError("invalid graded trade IDs")
                    for result in daily.get("peak_results", {}).values():
                        if (not isinstance(result, dict) or type(result.get("win")) is not bool
                                or result.get("strategy") not in ("main", "fallback")
                                or result.get("timing", "unknown") not in PEAK_TIMINGS):
                            raise ValueError("invalid peak result")
                    for strategy in (("main", "fallback") if "peak_results" in daily else ()):
                        history = daily.get(strategy)
                        if not isinstance(history, list) or any(
                            not isinstance(review, dict) or type(review.get("wins")) is not int
                            or not 0 <= review["wins"] <= 5 or review.get("through_trade") != (index + 1) * 5
                            or type(review.get("sensitivity", 0)) is not int
                            or abs(review.get("sensitivity", 0)) > SENSITIVITY_LIMIT
                            for index, review in enumerate(history)
                        ):
                            raise ValueError("invalid peak review history")
                        if len(history) * 5 > sum(result["strategy"] == strategy for result in daily["peak_results"].values()):
                            raise ValueError("peak reviews exceed graded results")
                fallback_reviews = self.data["fallback_reviews"]
                if not isinstance(fallback_reviews, list) or any(
                    not isinstance(review, dict) or type(review.get("wins")) is not int
                    or not 0 <= review["wins"] <= 5 for review in fallback_reviews
                ) or len(fallback_reviews) * 5 > sum(trade.get("fallback") is True for trade in loaded["trades"]):
                    raise ValueError("invalid fallback reviews")
                if daily and daily.get("fallback_logger") == LOGGER_RULES:
                    cohort = self._tier_sessions(fallback=True)
                    if len(fallback_reviews) != len(cohort) // 5:
                        raise ValueError("fallback reviews do not cover the current epoch")
                    for index, review in enumerate(fallback_reviews):
                        start = index * 5
                        expected = self._fallback_result(cohort[start:start + 5])
                        if (review.get("through_trade") != start + 5
                                or any(review.get(key) != value for key, value in expected.items())):
                            raise ValueError("fallback review disagrees with settled fills")
                    self._validate_entry_reviews(daily)
                if self.data["top_movers"] is not None:
                    _validate_top_movers(self.data["top_movers"], loaded["trades"])
                # Old logs do not need migration. Rebuild derived data in memory
                # even if an obsolete or edited snapshot was present in a seed.
                self._refresh_rolling_reviews()
            except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as error:
                raise RuntimeError("Equity performance ledger unreadable or belongs to another account; reconcile before startup") from error
        else:
            if self.path.with_suffix(".orders.log").exists() or self.path.with_suffix(self.path.suffix + ".tmp").exists():
                raise RuntimeError("Missing paper ledger with prior activity. Reconcile before startup.")
            self.save()

    def _refresh_rolling_reviews(self) -> None:
        self.data.pop("rolling_reviews", None)
        if (self.data["daily_reviews"] or {}).get("strategy") != STRATEGY_EPOCH:
            return
        try:
            self.data["rolling_reviews"] = self.rolling_reviews()
        except Exception as error:
            # A failed diagnostic must neither retain a stale verdict nor
            # prevent the authoritative fill, review or board from committing.
            logging.getLogger("god_help_tradebot").warning("[rolling_reviews_gap] %s", type(error).__name__)

    def save(self) -> None:
        if self._rolling_dirty:
            # Live settlements and board grades publish together with the new
            # snapshot. Disposable replay ledgers defer save until final flush.
            self._refresh_rolling_reviews()
            self._rolling_dirty = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _publish(self.path, json.dumps(self.data, indent=2) + "\n")

    def begin_submission(self, orders, role, now, *, campaign=None, closing_reason=None, **meta):
        """Save both legs and the uncertainty barrier in a single atomic publication."""
        first = orders[0]
        ids = [order.client_order_id for order in orders]
        if (self.data.get("submission_uncertain") or not all(ids) or len(ids) != len(set(ids))
                or any(key in self.data["orders"] or key in self.data["fills"] for key in ids)):
            raise RuntimeError("Duplicate or unresolved paper intent")
        intent = dict(symbol=first.symbol, role=role, client_order_id=ids[0], ids=ids,
                      side=first.side.value, quantity=first.quantity, at=now.isoformat(),
                      error_type="awaiting_receipt")
        if first.combo_id:
            intent["combo_id"] = first.combo_id
        if campaign is not None:
            intent["campaign"] = campaign
        if closing_reason:
            intent["closing_reason"] = closing_reason
        self.data["submission_uncertain"] = intent
        for order in orders:
            self.track_order(order, role, _batch=True, **meta)
            self.data["orders"][order.client_order_id]["submitted_at"] = now.isoformat()
            if role == "ENTRY" and campaign:
                # Preserve decision-time facts even if a cancellation races the first fill.
                record = self.data["orders"][order.client_order_id]
                if "budget" in campaign:
                    record["allocation_budget_usd"] = str(campaign["budget"])
                signals = campaign.get("entry_signals")
                if isinstance(signals, dict) and signals:
                    record["entry_signals"] = deepcopy(signals)
        self.save()
        for key in ids:
            append_event(self.path.with_suffix(".orders.log"), key, self.data["orders"][key], "intent", now)

    def _observation(self, key, record, event, now, order=None):
        try:
            append_event(self.path.with_suffix(".orders.log"), key, record, event, now, order)
        except OSError:
            # The authoritative intent and fill ledger still protect the position.
            logging.getLogger("god_help_tradebot").error("[recording_gap] paper order observation unavailable")

    def submission_result(self, event, now, error=None):
        intent = self.data["submission_uncertain"]
        if event not in {"accepted", "uncertain", "recovered", "rejected", "throttled", "expired"}:
            raise ValueError("Unknown submission outcome")
        records = {key: self.data["orders"][key] for key in intent["ids"]}
        if event == "uncertain":
            intent["error_type"] = type(error).__name__
        else:
            if event in {"rejected", "throttled", "expired"}:
                for key in records:
                    del self.data["orders"][key]
            elif intent.get("campaign") is not None and intent["role"] == "ENTRY":
                # A boundary can be observed while the broker receipt is missing.
                # Recover the order for reconciliation without reopening a stopped campaign.
                trade = self.data["active"].get(intent["symbol"])
                if not trade or not trade.get("allocation_stop_reason"):
                    self.data["allocation"] = intent["campaign"]
            elif intent["role"] == "EXIT" and intent.get("closing_reason") in ("closing_minute", "missed_prior_close"):
                trade = self.data["active"].get(intent["symbol"])
                if trade:
                    trade.setdefault("exit_trigger", intent["closing_reason"])
            del self.data["submission_uncertain"]
        self.save()
        for key, record in records.items():
            self._observation(key, record, event, now)

    def key(self, order: PaperOrder) -> str:
        return order.client_order_id or str(order.order_id)

    def start_daily_reviews(self, now: datetime) -> None:
        """Start new review batches: neither wins nor ranks from the unbounded universe are band evidence."""
        previous = self.data["daily_reviews"]
        if previous is not None and previous.get("strategy") == STRATEGY_EPOCH:
            return
        # Attribute a pre-migration entry to its original strategy even if its first fill arrives later.
        for order in self.data["orders"].values():
            if order["role"] == "ENTRY":
                order.setdefault("entry_strategy", (previous or {}).get("strategy") or "legacy")
        self.data["review_archives"].append({
            "archived_at": now.isoformat(), "reviews": self.data["reviews"],
            "fallback_reviews": self.data["fallback_reviews"], "adaptive": self.data["adaptive"],
            "loss_adaptive": self.data["loss_adaptive"],
            "loss_refinement_history": self.data["loss_refinement_history"],
            "take_profit_sessions": self.data["take_profit_sessions"],
            "daily_reviews": previous, "top_movers": self.data["top_movers"],
            "top_movers_retained": False,
            "profit_reserve_usd": self.data["profit_reserve_usd"],
            "execution_refinement": self.data["execution_refinements"]["active"],
            "paused": self.data["paused"], "pause_reason": self.data.get("pause_reason"),
        })
        self.data["daily_reviews"] = {
            "strategy": STRATEGY_EPOCH,
            "started_at": now.isoformat(), "trade_offset": len(self.data["trades"]),
            "carried_trade_ids": [],
            # Peak study: one graded result per trade, and one review list per tier. Each review stores the
            # tier's peak sensitivity after it, so the adaptation survives restarts and resets only with the epoch.
            "main": [], "fallback": [], "peak_results": {},
        }
        self.data["reviews"] = []
        self.data["fallback_reviews"] = []
        self.data["adaptive"] = {}
        # Gate tightening learned under another strategy does not describe this one.
        self.data["loss_adaptive"] = {}
        self.data["loss_refinement_history"] = []
        self.data["top_movers"] = None
        self._rolling_dirty = True
        if previous is None or previous.get("strategy") not in EARLIER_EPOCHS[1:]:
            self.data["profit_reserve_usd"] = "0.00"
        self.data["execution_refinements"]["active"] = None
        self.data["take_profit_sessions"] = {}
        self.data["reviewed_count"] = len(self.data["trades"])
        if self.data.get("pause_reason") in LIMIT_PAUSE_REASONS:
            self.data["paused"] = False
            self.data.pop("pause_reason", None)
        self.save()

    def review_trades(self, *, start: int = 0) -> list[dict[str, Any]]:
        daily = self.data["daily_reviews"]
        if daily is None:
            return self.data["trades"][start:] if start else self.data["trades"]
        return [trade for trade in _epoch_trades(self.data["trades"], daily, start=start)
                if self.win_review_eligible(trade)]

    def rolling_reviews(self, *, start: int = 0,
                        fee_per_share: Decimal = MODELED_FEE_PER_SHARE) -> dict[str, Any]:
        """A read-only view. The absolute start cursor can exclude pre-replay seed trades."""
        if type(start) is not int or not 0 <= start <= len(self.data["trades"]):
            raise ValueError("invalid rolling review cursor")
        trades = self.review_trades(start=start)
        section = self.data.get("top_movers")
        tracked = {t["trade_id"] for t in self.top_mover_trades()} if section is not None else None
        return summarize_trades(trades, (section or {}).get("results", {}), tracked, fee_per_share)

    def win_review_eligible(self, trade: dict[str, Any]) -> bool:
        """All actual outcomes from the band entry policy count, including adverse market fills."""
        daily = self.data["daily_reviews"]
        if daily is None or daily.get("strategy") != STRATEGY_EPOCH:
            return True
        return trade.get("strategy") == STRATEGY_EPOCH  # an older position can close after migration

    @property
    def recovery_ids(self) -> frozenset[str]:
        return frozenset(self.data["orders"])

    def track_order(self, order: PaperOrder, role: str, *, fallback: bool = False,
                    chase_anchor: Decimal | None = None, overnight_hold: bool = False,
                    basis: Decimal | None = None, entry_profile: str | None = None, _batch=False) -> None:
        key = self.key(order)
        if key not in self.data["orders"]:
            self.data["orders"][key] = {
                "symbol": order.symbol, "side": order.side.value,
                "quantity": order.quantity, "role": role,
                "order_type": order.order_type.value,
                "limit_price": str(order.limit_price) if order.limit_price is not None else None,
                "stop_price": str(order.stop_price) if order.stop_price is not None else None,
                "trading_session": order.trading_session, "time_in_force": order.time_in_force,
                "chase_anchor": str(chase_anchor or order.limit_price) if (chase_anchor or order.limit_price) is not None else None,
            }
            if getattr(order, "leg", None) is not None:
                self.data["orders"][key].update(leg=order.leg, combo_id=order.combo_id)
            if basis is not None:
                self.data["orders"][key]["basis"] = str(basis)
            if role == "ENTRY" and fallback:
                self.data["orders"][key]["fallback"] = True
            if role == "ENTRY" and entry_profile:
                self.data["orders"][key]["entry_profile"] = entry_profile
            if role == "ENTRY" and overnight_hold and order.side.value == "BUY":
                self.data["orders"][key]["overnight_hold"] = True
            if not _batch:
                self.save()

    def record_fill(self, order: PaperOrder, role: str, now: datetime) -> None:
        key = self.key(order)
        tracked = self.data["orders"].get(key)
        journaled = tracked and tracked.get("submitted_at")
        quantity = getattr(order, "filled_quantity", 0)
        if not quantity and order.status.value == "FILLED":
            quantity = order.quantity
        if not quantity or order.fill_price is None:
            if quantity and order.fill_price is None:
                self.data["paused"] = True
                self.data["pause_reason"] = "Filled quantity has no execution price; reconcile performance ledger"
                self.save()
            if order.status.value == "CANCELED" and not quantity:
                if self.data["orders"].pop(key, None) is not None:
                    self.save()
                    if journaled:
                        event = "rejected" if order.broker_status in ("REJECTED", "FAILED") else "canceled"
                        self._observation(key, tracked, event, now, order)
            return
        price = Decimal(str(order.fill_price))
        if not price.is_finite() or price <= 0:
            raise RuntimeError("Unpriced equity fill; performance reconciliation required")
        prior = self.data["fills"].get(key, {"quantity": 0, "notional": "0"})
        delta = quantity - prior["quantity"]
        if delta < 0:
            raise RuntimeError("Equity filled quantity moved backwards; reconciliation required")
        if delta == 0:
            if price * quantity != Decimal(prior["notional"]):
                self.data["paused"] = True
                self.data["pause_reason"] = "Execution price changed after recording; manual P&L reconciliation required"
                self.save()
                return
            if order.status.value != "OPEN":
                if self.data["orders"].pop(key, None) is not None:
                    self.save()
                    if journaled:
                        self._observation(key, tracked, order.status.value.lower(), now, order)
            return
        notional = price * quantity
        incremental = notional - Decimal(prior["notional"])
        trade = self.data["active"].get(order.symbol)
        if role == "ENTRY":
            if trade is None:
                trade = {
                    "trade_id": uuid.uuid4().hex, "symbol": order.symbol,
                    "direction": "short" if order.side.value == "SHORT" else "long",
                    "opened_at": now.isoformat(), "entry_quantity": 0,
                    "entry_notional": "0", "exit_quantity": 0, "exit_notional": "0",
                }
                if self.data["orders"].get(key, {}).get("fallback") is True:
                    trade["fallback"] = True
                allocation = self.data.get("allocation")
                budget = (tracked or {}).get("allocation_budget_usd")
                signals = (tracked or {}).get("entry_signals")
                if allocation and allocation["key"] == key and allocation["symbol"] == order.symbol:
                    budget = allocation["budget"]
                    signals = signals or allocation.get("entry_signals")
                if isinstance(signals, dict) and signals:
                    trade["entry_signals"] = deepcopy(signals)
                if budget is not None:
                    trade.update(allocation_budget_usd=str(budget), entry_chunks=0)
                if journaled and (submitted := datetime.fromisoformat(tracked["submitted_at"])).astimezone(
                        EASTERN).date() != now.astimezone(EASTERN).date():
                    # A prior-session DAY entry discovered late is overdue.
                    # Preserve the observation time and exclude it from promotion.
                    trade["submitted_session"] = submitted.astimezone(EASTERN).date().isoformat()
                    trade["promotion_eligible"] = False
                if profile := self.data["orders"].get(key, {}).get("entry_profile"):
                    trade["entry_profile"] = profile
                if self.data["orders"].get(key, {}).get("overnight_hold") is True:
                    trade["overnight_hold"] = True
                if self.data["daily_reviews"] is not None:
                    trade["daily_peak"] = True
                    if "strategy" in self.data["daily_reviews"]:
                        trade["strategy"] = (self.data["orders"].get(key, {}).get("entry_strategy")
                                             or self.data["daily_reviews"]["strategy"])
                self.data["active"][order.symbol] = trade
            if not prior["quantity"] and "entry_chunks" in trade:
                trade["entry_chunks"] += 1
            trade["entry_quantity"] += delta
            trade["entry_notional"] = str(Decimal(trade["entry_notional"]) + incremental)
        elif trade is None:
            self.data["paused"] = True
            self.data["pause_reason"] = "Exit fill lacks a recorded entry; reconcile performance ledger"
        else:
            if trade["exit_quantity"] + delta > trade["entry_quantity"]:
                self.data["paused"] = True
                self.data["pause_reason"] = "Equity exits exceed recorded entries; reconciliation required"
                self.save()
                return
            trade["exit_quantity"] += delta
            trade["exit_notional"] = str(Decimal(trade["exit_notional"]) + incremental)
            trade["last_exit_fill_at"] = now.isoformat()
        self.data["fills"][key] = {"quantity": quantity, "notional": str(notional)}
        if order.status.value != "OPEN":
            self.data["orders"].pop(key, None)
        self.save()
        if journaled:
            self._observation(key, tracked, "partial" if order.status.value == "OPEN" else order.status.value.lower(), now, order)

    def finalize(self, positions: dict[str, Position], now: datetime, config: BotConfig,
                 min_confirmation: float) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        completed = []
        for symbol, trade in list(self.data["active"].items()):
            position = positions.get(symbol)
            if position is not None and position.quantity:
                continue
            if any(order["symbol"] == symbol for order in self.data["orders"].values()):
                continue
            if trade["entry_quantity"] != trade["exit_quantity"]:
                if not trade["exit_quantity"]:
                    continue
                self.data["paused"] = True
                self.data["pause_reason"] = "Position disappeared without matching exit fills; manual reconciliation required"
                continue
            pnl = Decimal(trade["exit_notional"]) - Decimal(trade["entry_notional"])
            if trade["direction"] == "short":
                pnl = -pnl
            record = {**trade, "closed_at": now.isoformat(), "realized_pnl_usd": str(pnl.quantize(Decimal("0.01"))),
                      "entry_average_price": str(Decimal(trade["entry_notional"]) / trade["entry_quantity"]),
                      "exit_average_price": str(Decimal(trade["exit_notional"]) / trade["exit_quantity"]),
                      "outcome": "win" if pnl > 0 else "loss" if pnl < 0 else "flat"}
            if config.timed_trailing_mode and trade.get("strategy") == STRATEGY_EPOCH:
                record["diagnostic"] = trade_diagnostic(record)
            self.data["trades"].append(record)
            # Single-loss tightening is confined to legacy strategies.
            if (not config.timed_trailing_mode and pnl < 0 and self.win_review_eligible(record)
                    and (self.data["daily_reviews"] is None or trade.get("fallback") is not True)):
                record["loss_refinement"] = self._refine_after_loss(record, now, config, min_confirmation)
            completed.append(record)
            del self.data["active"][symbol]
        recovered_fill_pause = (
            self.data.get("pause_reason") == "Filled quantity has no execution price; reconcile performance ledger"
            and not self.data["active"]
            and not self.data["orders"]
            and not any(position.quantity for position in positions.values())
        )
        if recovered_fill_pause:
            self.data["paused"] = False
            self.data.pop("pause_reason", None)
        reviews = []
        daily = self.data["daily_reviews"] is not None
        eligible = self.review_trades()
        if (completed and daily and config.timed_trailing_mode
                and self.data["daily_reviews"].get("strategy") == STRATEGY_EPOCH):
            self.data["daily_reviews"]["fallback_logger"] = LOGGER_RULES
            self._review_main_entries(now, config, min_confirmation)
            reviews.extend(self._review_fallback(now))
        start = len(self.data["reviews"]) * 5 if daily else self.data["reviewed_count"]
        while len(eligible) - start >= 5:
            window = eligible[start:start + 5]
            wins = sum(trade["outcome"] == "win" for trade in window)
            main = [trade for trade in window if trade.get("fallback") is not True]
            fallback = [trade for trade in window if trade.get("fallback") is True]
            changes = {}
            at_limits = False
            # The combined win logger still counts both tiers. The fourth logger controls fallback changes.
            if (not config.timed_trailing_mode and wins < 4
                    and (not daily or any(trade["outcome"] != "win" for trade in main))):
                changes = self._tighten_main(config, min_confirmation)
                if not changes:
                    at_limits = True
                    if not daily:
                        self.data["paused"] = True
                        self.data["pause_reason"] = "Four-of-five trade target missed at all tightening limits"
            review = {"through_trade": start + 5, "reviewed_at": now.isoformat(),
                      "wins": wins, "trades": 5, "target_wins": 4, "changes": changes,
                      "paused": self.data["paused"]}
            if daily:
                review["realized_pnl_usd"] = str(sum((Decimal(trade["realized_pnl_usd"]) for trade in window), Decimal("0.00")))
                review["cumulative_pnl_usd"] = str(sum((Decimal(trade["realized_pnl_usd"]) for trade in eligible[:start + 5]), Decimal("0.00")))
                if self.data["daily_reviews"].get("strategy") == STRATEGY_EPOCH:
                    review["price_basis"] = "entry_quote; all realized fills included"
                review.update({
                    "main_trades": len(main), "main_wins": sum(trade["outcome"] == "win" for trade in main),
                    "fallback_trades": len(fallback), "fallback_wins": sum(trade["outcome"] == "win" for trade in fallback),
                    "fallback_miss": wins < 4 and any(trade["outcome"] != "win" for trade in fallback),
                    "at_limits": at_limits,
                })
            self.data["reviews"].append(review)
            if daily:
                review["fallback_level"] = self.fallback_tightening_level
            start += 5
            # Keep the ledger cursor on the actual last reviewed trade even when some fills were ineligible.
            self.data["reviewed_count"] = self.data["trades"].index(window[-1]) + 1 if daily else start
            reviews.append(review)
        if completed and not daily:
            reviews.extend(self._review_fallback(now))
        if completed and daily:
            self._rolling_dirty = True
        if completed or reviews or self.data["paused"] or recovered_fill_pause:
            self.save()
        return completed, reviews

    @property
    def fallback_tightening_level(self) -> int:
        """Keep the active strategy's fallback level independent of mixed-tier review boundaries."""
        if (self.data["daily_reviews"] or {}).get("fallback_logger") == LOGGER_RULES:
            return min(4, sum(not review["passed"] for review in self.data["fallback_reviews"]))
        if self.data["daily_reviews"] is not None:
            return min(4, sum(review.get("fallback_miss") is True for review in self.data["reviews"]))
        return min(4, sum(review["wins"] < 4 for review in self.data["fallback_reviews"]))

    # --- Peak study: every daily trade, main and fallback, is graded against the extreme reached after entry ---

    @staticmethod
    def _is_peak_trade(trade: dict[str, Any]) -> bool:
        return bool(trade.get("daily_peak"))

    @staticmethod
    def peak_tier(trade: dict[str, Any]) -> str:
        return "fallback" if trade.get("fallback") else "main"

    def peak_sensitivity(self, strategy: str) -> int:
        """Persistent exit sensitivity of a tier: positive exits earlier, negative later, 0 until a review moves it."""
        daily = self.data["daily_reviews"]
        history = daily.get(strategy) if daily else None
        return int(history[-1].get("sensitivity", 0)) if history else 0

    def peak_params(self, strategy: str, config: BotConfig) -> PeakParams:
        """The detector parameters a tier trades with: the configured (lab-tunable) base plus its learned sensitivity."""
        return PeakParams(
            exit_score=config.peak_exit_score, confirm_polls=config.peak_confirm_polls,
            min_run_percent=config.peak_min_run_percent, reversal_percent=config.peak_reversal_percent,
            sensitivity=self.peak_sensitivity(strategy), news_weight=config.peak_news_weight,
        )

    def note_exit_trigger(self, symbol: str, trigger: str, detail: str | None = None) -> None:
        """Remember why an open trade started exiting (the first reason wins); the peak study reports it."""
        trade = self.data["active"].get(symbol)
        if trade is None or "exit_trigger" in trade:
            return
        trade["exit_trigger"] = trigger
        if detail:
            trade["exit_detail"] = detail[:600]
        self.save()

    def grade_peak(self, trade: dict[str, Any], now: datetime, high: Decimal, low: Decimal, tolerance: float,
                   range_fraction: float = 0.0, *, extreme_at: datetime | None = None) -> list[dict[str, Any]]:
        """Grade one trade's exit price against the extreme reached between entry and the closing minute.

        A win is an exit within `tolerance` percent of the post-entry high (long) or low (short), or within
        `range_fraction` of the post-entry high-low range of it, whichever band is wider. Only the price counts:
        a peak call, the closing-minute backstop and a stop all earn a win if they sold (or covered) at the
        extreme. A miss is labelled "early" (the price kept going after we left) or "late" (the extreme had
        already passed), which drives the persistent sensitivity.
        """
        daily = self.data["daily_reviews"]
        if daily is None or not self._is_peak_trade(trade) or trade["trade_id"] in daily["peak_results"]:
            return []
        opened = datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN)
        closed = datetime.fromisoformat(trade.get("last_exit_fill_at", trade["closed_at"])).astimezone(EASTERN)
        session = get_trading_session(opened.date())
        if session is None or now.astimezone(EASTERN) < session.market_close:
            return []
        if closed.date() != opened.date():
            return self.record_missed_peak(trade, now, tolerance, "closed_on_a_later_day")
        if any(not value.is_finite() or value <= 0 for value in (high, low)) or low > high:
            return []
        exit_price = Decimal(trade["exit_average_price"])
        on_time = closed < session.exit_time
        if on_time and not low <= exit_price <= high:
            return []
        short = trade["direction"] == "short"
        extreme = low if short else high
        distance = max(Decimal("0"), ((exit_price - low) / low if short else (high - exit_price) / high) * 100)
        allowed = peak_allowed_percent(extreme, high, low, tolerance, range_fraction)
        win = distance <= allowed
        if win:
            timing = "peak"
        elif extreme_at is None:
            timing = "unknown"
        else:
            timing = "early" if closed < extreme_at.astimezone(EASTERN) else "late"
        strategy = self.peak_tier(trade)
        daily["peak_results"][trade["trade_id"]] = {
            "strategy": strategy, "win": win, "on_time": on_time, "timing": timing,
            "high": str(high), "low": str(low), "exit_price": str(exit_price),
            "distance_percent": str(distance.quantize(Decimal("0.0001"))),
            "allowed_percent": str(allowed.quantize(Decimal("0.0001"))),
            "exit_trigger": trade.get("exit_trigger", "unknown"), "exit_detail": trade.get("exit_detail"),
            "extreme_at": extreme_at.astimezone(EASTERN).isoformat() if extreme_at else None,
            "exit_at": closed.isoformat(), "graded_at": now.isoformat(),
        }
        return self._peak_reviews(strategy, now, tolerance)

    def record_missed_peak(self, trade: dict[str, Any], now: datetime, tolerance: float,
                           reason: str = "unclosed_at_close") -> list[dict[str, Any]]:
        """A trade that could not be graded against its own session (still open at the close, or closed on a later
        day) counts as a miss with unknown timing."""
        daily = self.data["daily_reviews"]
        if daily is None or not self._is_peak_trade(trade) or trade["trade_id"] in daily["peak_results"]:
            return []
        session = get_trading_session(datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN).date())
        if session is None or now.astimezone(EASTERN) < session.market_close:
            return []
        if reason == "unclosed_at_close" and trade["exit_quantity"] >= trade["entry_quantity"]:
            return []
        trade["peak_window_missed"] = True
        strategy = self.peak_tier(trade)
        daily["peak_results"][trade["trade_id"]] = {
            "strategy": strategy, "win": False, "on_time": False, "timing": "unknown", "reason": reason,
            "exit_trigger": trade.get("exit_trigger", "unknown"), "graded_at": now.isoformat(),
        }
        return self._peak_reviews(strategy, now, tolerance)

    def _peak_reviews(self, strategy: str, now: datetime, tolerance: float) -> list[dict[str, Any]]:
        daily = self.data["daily_reviews"]
        reviews = []
        eligible = sorted(
            (item for item in self.data["trades"][daily["trade_offset"]:] + list(self.data["active"].values())
             if self._is_peak_trade(item) and self.peak_tier(item) == strategy),
            key=lambda item: (item["opened_at"], item["trade_id"]),
        )
        start = len(daily[strategy]) * 5
        while len(eligible) - start >= 5:
            window = eligible[start:start + 5]
            if any(item["trade_id"] not in daily["peak_results"] for item in window):
                break
            results = [daily["peak_results"][item["trade_id"]] for item in window]
            wins = sum(result["win"] for result in results)
            detector_calls = [result for result in results if result.get("exit_trigger") == "peak_exit_order"]
            before = self.peak_sensitivity(strategy)
            after = before
            if wins < 4:
                after = max(-SENSITIVITY_LIMIT, min(SENSITIVITY_LIMIT, before + _sensitivity_step(results)))
            review = {"strategy": strategy, "wins": wins, "trades": 5, "target_wins": 4,
                      "detector_triggers": len(detector_calls), "detector_hits": sum(result["win"] for result in detector_calls),
                      "through_trade": start + 5, "reviewed_at": now.isoformat(),
                      "tolerance_percent": tolerance, "sensitivity_before": before, "sensitivity": after,
                      "early": sum(result.get("timing") == "early" for result in results),
                      "late": sum(result.get("timing") == "late" for result in results),
                      "at_limit": wins < 4 and abs(after) == SENSITIVITY_LIMIT and after == before,
                      "misses": [
                          {"symbol": item["symbol"], "direction": item["direction"],
                           **{key: result.get(key)
                              for key in ("timing", "distance_percent", "allowed_percent", "exit_trigger", "reason")}}
                          for item, result in zip(window, results) if not result["win"]
                      ]}
            daily[strategy].append(review)
            reviews.append(review)
            start += 5
        self.save()
        return reviews

    # --- Top Gainer / Top Loser reviews (main strategy only) -----------------------

    @staticmethod
    def _is_main_trade(trade: dict[str, Any]) -> bool:
        return bool(trade.get("daily_peak")) and not trade.get("fallback")

    def ensure_top_movers(self, now: datetime) -> dict[str, Any]:
        """Create the persistent top-mover section once; grading starts with the newest gradable day."""
        section = self.data.get("top_movers")
        if section is not None:
            return section
        from .topmovers import capturable_day, trade_day

        reference = capturable_day(now) or now.astimezone(EASTERN).date()
        trades = self.data["trades"]
        offset = next((index for index, trade in enumerate(trades) if trade_day(trade) >= reference), len(trades))
        if self.data["daily_reviews"] is not None:
            offset = max(offset, self.data["daily_reviews"]["trade_offset"])
        section = {"started_at": now.isoformat(), "trade_offset": offset, "results": {},
                   "list": [], "top3": [], "research_floor": {"list": 0, "top3": 0}, "floor_history": []}
        self.data["top_movers"] = section
        self._rolling_dirty = True
        self.save()
        return section

    def top_mover_trades(self) -> list[dict[str, Any]]:
        section = self.data.get("top_movers")
        if section is None:
            return []
        return [trade for trade in _epoch_trades(self.data["trades"], section)
                if self._is_main_trade(trade) and self.win_review_eligible(trade)]

    def top_mover_pending(self) -> list[dict[str, Any]]:
        section = self.data.get("top_movers")
        if section is None:
            return []
        return [trade for trade in self.top_mover_trades() if trade["trade_id"] not in section["results"]]

    def top_mover_level(self, kind: str) -> int:
        """Only actual missed 4/5 reviews tighten band-era selection; legacy floors remain auditable."""
        from .topmovers import review_level

        section = self.data.get("top_movers")
        if section is None:
            return 0
        level = review_level(section[kind])
        return level if self._band_mover_reviews() else max(level, section["research_floor"][kind])

    def _band_mover_reviews(self) -> bool:
        return (self.data["daily_reviews"] or {}).get("strategy") == STRATEGY_EPOCH

    def record_top_mover(self, trade: dict[str, Any], result: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
        """Store one trade's list placement (or unavailability) and run any due 5-trade reviews."""
        section = self.data["top_movers"]
        if trade["trade_id"] in section["results"] or not self._is_main_trade(trade) or not self.win_review_eligible(trade):
            return []
        from .topmovers import trade_day

        section["results"][trade["trade_id"]] = {
            **result, "symbol": trade["symbol"], "direction": trade["direction"],
            "day": trade_day(trade).isoformat(), "graded_at": now.isoformat(),
        }
        reviews = self._review_top_movers(now)
        self._rolling_dirty = True
        self.save()
        return reviews

    def _review_top_movers(self, now: datetime) -> list[dict[str, Any]]:
        from .topmovers import KINDS, MAX_LEVEL, review_level

        section = self.data["top_movers"]
        graded = []
        for trade in self.top_mover_trades():
            result = section["results"].get(trade["trade_id"])
            if result is None:
                break  # reviews follow trade order; wait for the earliest ungraded trade
            if result["status"] == "graded":
                graded.append((trade, result))
        reviews = []
        for kind in KINDS:
            history = section[kind]
            hit = "on_list" if kind == "list" else "top3"
            start = len(history) * 5
            while len(graded) - start >= 5:
                window = graded[start:start + 5]
                wins = sum(result[hit] is True for _, result in window)
                review = {"kind": kind, "wins": wins, "trades": 5, "target_wins": 4,
                          "through_trade": start + 5, "reviewed_at": now.isoformat(),
                          "symbols": [trade["symbol"] for trade, _ in window],
                          "ranks": [result["best_rank"] for _, result in window],
                          "review_level": min(MAX_LEVEL, review_level(history) + (wins < 4)),
                          "investigation": [
                              {"symbol": trade["symbol"], "direction": trade["direction"], "day": result["day"],
                               "rank": result["best_rank"], "leaders": result.get("leaders", [])}
                              for trade, result in window if result[hit] is not True
                          ]}
                history.append(review)
                review["level"] = self.top_mover_level(kind)
                reviews.append(review)
                start += 5
        return reviews

    def raise_top_mover_floor(self, kind: str, level: int, now: datetime, source: str) -> bool:
        """Legacy floor setter; no independently validated floor authority exists for the band epoch."""
        from .topmovers import MAX_LEVEL

        if self._band_mover_reviews():
            return False
        section = self.ensure_top_movers(now)
        level = max(0, min(MAX_LEVEL, int(level)))
        if level <= section["research_floor"][kind]:
            return False
        section["floor_history"].append({"kind": kind, "from": section["research_floor"][kind], "to": level,
                                         "raised_at": now.isoformat(), "source": source})
        section["research_floor"][kind] = level
        self.save()
        return True

    @staticmethod
    def _fallback_result(window: list[dict[str, Any]]) -> dict[str, Any]:
        from .target_objective import summarize_tier
        rows = [{"main": False, "direction": trade["direction"], **fallback_outcomes(trade)} for trade in window]
        metric = fallback_metrics(rows)
        net = sum((net_pnl(trade) for trade in window), Decimal(0))
        return {"wins": metric["hits"], "net_pnl_usd": str(net), "net_expectancy_usd": str(net / len(window)),
                "target_objectives": summarize_tier(rows, False),
                "passed": fallback_passed(metric), "by_direction": metric["by_direction"],
                "by_profile": metric["by_profile"], "by_exit_trigger": metric["by_exit_trigger"]}

    def _tier_sessions(self, *, fallback: bool) -> list[dict[str, Any]]:
        """Allow one settled entry per session to vote on each tier's entry policy."""
        first: dict[date, dict[str, Any]] = {}
        for trade in self.review_trades():
            if bool(trade.get("fallback")) == fallback and trade.get("promotion_eligible", True) is True:
                first.setdefault(trade_day(trade), trade)
        return list(first.values())

    @staticmethod
    def _main_result(window: list[dict[str, Any]]) -> dict[str, Any]:
        from .target_objective import miss_inputs, summarize_tier
        net = [net_pnl(trade) for trade in window]
        rows = []
        for trade, pnl in zip(window, net):
            hit = realized_target(trade)
            rows.append(dict(main=True, realized_target=hit, net_pnl=float(pnl), **miss_inputs(trade, hit)))
        return {"target_objectives": summarize_tier(rows, True), "trade_ids": [trade["trade_id"] for trade in window],
                "sessions": [trade_day(trade).isoformat() for trade in window],
                "wins": sum(value > 0 for value in net), "net_pnl_usd": str(sum(net, Decimal(0))),
                "realized_targets": sum(realized_target(trade) for trade in window)}

    def _validate_entry_reviews(self, daily: dict[str, Any]) -> None:
        trades = self._tier_sessions(fallback=False)
        history = daily["main_entry_reviews"]
        if not isinstance(history, list) or len(history) != len(trades) // 5:
            raise ValueError("incomplete main review history")
        for index, review in enumerate(history):
            start = index * 5
            expected = self._main_result(trades[start:start + 5])
            if (not isinstance(review, dict) or review.get("through_main_trade") != start + 5
                    or any(review.get(key) != value for key, value in expected.items())
                    or (review["wins"] >= 4 and review.get("changes"))):
                raise ValueError("main review disagrees with settled fills")

    def _review_main_entries(self, now: datetime, config: BotConfig, min_confirmation: float) -> None:
        """Only an independent five-session main batch can change main gates, at most one step."""
        history = self.data["daily_reviews"].setdefault("main_entry_reviews", [])
        trades = self._tier_sessions(fallback=False)
        for start in range(5 * len(history), len(trades) - 4, 5):
            window = trades[start:start + 5]
            result = self._main_result(window)
            missed = result["wins"] < 4
            changes = self._tighten_main(config, min_confirmation) if missed else {}
            review = {**result, "through_main_trade": start + 5, "reviewed_at": now.isoformat(),
                      "trades": 5, "target_wins": 4, "changes": changes, "at_limits": missed and not changes,
                      "paused": self.data["paused"]}
            history.append(review)
            if missed:
                self.data["loss_refinement_history"].append(review)
                window[-1]["loss_refinement"] = review

    def _review_fallback(self, now: datetime) -> list[dict[str, Any]]:
        history = self.data["fallback_reviews"]
        trades = (self._tier_sessions(fallback=True) if self.data["daily_reviews"] is not None
                  else [trade for trade in self.review_trades() if trade.get("fallback") is True])
        start = len(history) * 5
        if len(trades) - start < 5:
            return []
        new_reviews = []
        cumulative = sum((Decimal(trade["realized_pnl_usd"]) for trade in trades[:start]), Decimal("0.00"))
        for offset in range(start, len(trades) - 4, 5):
            window = trades[offset:offset + 5]
            wins = sum(trade["outcome"] == "win" for trade in window)
            pnl = sum((Decimal(trade["realized_pnl_usd"]) for trade in window), Decimal("0.00"))
            cumulative += pnl
            previous_level = self.fallback_tightening_level
            review = {"kind": "fallback", "through_trade": offset + 5, "reviewed_at": now.isoformat(),
                      "wins": wins, "trades": 5, "target_wins": 4, "realized_pnl_usd": str(pnl),
                      "cumulative_pnl_usd": str(cumulative),
                      "tightening_level": min(4, previous_level + (wins < 4))}
            if (self.data["daily_reviews"] or {}).get("fallback_logger") == LOGGER_RULES:
                review.update(self._fallback_result(window))
                review["tightening_level"] = min(4, previous_level + int(not review["passed"]))
            history.append(review)
            new_reviews.append(review)
        return new_reviews

    _GATE_RULES = {
        "min_relative_volume": (0.25, 5.0), "min_signals_present": (1, 4),
        "max_spread_percent": (-0.1, 0.3), "min_confirmation_score": (0.03, 0.90),
    }

    def _gate_rules(self, config: BotConfig) -> dict[str, tuple[float, float]]:
        if not config.spread_cap_enabled:
            return {name: rule for name, rule in self._GATE_RULES.items() if name != "max_spread_percent"}
        if config.timed_trailing_mode:
            return {**self._GATE_RULES, "max_spread_percent": (-0.1, min(4.0, config.max_spread_percent))}
        return self._GATE_RULES

    def _tighten_main(self, config: BotConfig, min_confirmation: float) -> dict[str, float]:
        changes = {}
        for name, (step, limit) in self._gate_rules(config).items():
            default = min_confirmation if name == "min_confirmation_score" else getattr(config, name)
            current = self.data["adaptive"].get(name, default)
            updated = min(current + step, limit) if step > 0 else max(current + step, limit)
            if (step > 0 and updated > current) or (step < 0 and updated < current):
                changes[name] = round(updated, 4)
        self.data["adaptive"].update(changes)
        return changes

    def _refine_after_loss(self, trade: dict[str, Any], now: datetime, config: BotConfig,
                           min_confirmation: float) -> dict[str, Any]:
        """Tighten entry gates one bounded step after every losing main trade; survives restarts.

        At the limits the daily strategy keeps trading on the tightest gates (the fallback still
        guarantees the day's trade) rather than pausing; the legacy strategy pauses for review.
        """
        gates = self.data["loss_adaptive"]
        changes = {}
        for name, (step, limit) in self._gate_rules(config).items():
            current = gates.get(name, min_confirmation if name == "min_confirmation_score" else getattr(config, name))
            updated = min(current + step, limit) if step > 0 else max(current + step, limit)
            if updated != current:
                changes[name] = round(updated, 4)
        gates.update(changes)
        pause = not changes and self.data["daily_reviews"] is None
        if pause:
            self.data["paused"] = True
            self.data["pause_reason"] = "Loss refinement reached all tightening limits; manual review required"
        entry = {"trade_id": trade.get("trade_id"), "symbol": trade["symbol"], "refined_at": now.isoformat(),
                 "realized_pnl_usd": trade["realized_pnl_usd"], "changes": changes, "paused": pause}
        if not changes:
            entry["at_limits"] = True
        self.data["loss_refinement_history"].append(entry)
        return entry

    def effective_config(self, config: BotConfig) -> BotConfig:
        overrides = {name: value for name, value in self.data["adaptive"].items() if name != "min_confirmation_score"}
        for name, value in self.data["loss_adaptive"].items():
            if name == "min_confirmation_score":
                continue
            current = overrides.get(name, getattr(config, name))
            overrides[name] = min(current, value) if name == "max_spread_percent" else max(current, value)
        if not config.spread_cap_enabled:
            overrides.pop("max_spread_percent", None)
        return replace(config, **overrides)

    @property
    def prioritize_prepop(self) -> bool:
        sessions = [result for _, result in sorted(self.data["take_profit_sessions"].items()) if result is not None]
        return any(
            sum(result is True for result in sessions[start:start + 5]) < 4
            for start in range(0, len(sessions) - 4, 5)
        )

    def review_take_profit(self, now: datetime, *, observe: bool) -> list[tuple[str, bool, int, int]]:
        now = now.astimezone(EASTERN)
        sessions = self.data["take_profit_sessions"]
        today = get_trading_session(now.date())
        if observe and today and today.market_open <= now < today.market_close and now.date().isoformat() not in sessions:
            sessions[now.date().isoformat()] = None
            self.save()
        if self.data["active"] or self.data["orders"]:
            return []
        candidates = {day: False for day, result in sessions.items() if result is None}
        for trade in self.data["trades"]:
            if not trade.get("closed_at"):
                continue
            day = datetime.fromisoformat(trade["closed_at"]).astimezone(EASTERN).date().isoformat()
            if sessions.get(day) is True:
                continue
            entry = Decimal(trade["entry_notional"])
            exit_value = Decimal(trade["exit_notional"])
            profit = entry - exit_value if trade["direction"] == "short" else exit_value - entry
            hit = entry > 0 and profit >= entry * Decimal("0.30")
            if sessions.get(day) is False:
                if hit:
                    candidates[day] = True
                continue
            candidates[day] = candidates.get(day, False) or hit
        results = []
        for day, hit in sorted(candidates.items()):
            session = get_trading_session(datetime.fromisoformat(day).date())
            if session is None or now < session.market_close:
                continue
            sessions[day] = hit
            closed = [result for date, result in sorted(sessions.items()) if date <= day and result is not None]
            window = closed[((len(closed) - 1) // 5) * 5:]
            results.append((day, hit, sum(window), len(window)))
        if results:
            self.save()
        return results


__all__ = ["StateStore", "EquityPerformanceStore", "DEFAULT_STATE_FILE"]
