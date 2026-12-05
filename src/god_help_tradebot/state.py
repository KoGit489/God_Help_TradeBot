"""Persistent storage for monitoring state.

Exit plans are saved to a JSON file so a bot restart never leaves an open
position unmanaged. The store is a thin, atomic-write JSON file — no database
required for a single-machine bot.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .config import STRATEGY_EPOCH, BotConfig
from .monitor import ExitPlan
from .paper import PaperOrder, Position
from .schedule import EASTERN, get_trading_session

DEFAULT_STATE_FILE = Path("bot_state.json")
# Pauses caused only by exhausted gate tightening; a fresh strategy epoch resets the gates they describe.
LIMIT_PAUSE_REASONS = (
    "Four-of-five trade target missed at all tightening limits",
    "Loss refinement reached all tightening limits; manual review required",
)


def peak_allowed_percent(extreme: Decimal, high: Decimal, low: Decimal, tolerance: float, range_fraction: float) -> Decimal:
    """How far (percent of the extreme) an exit may sit from the day's high/low and still count as the peak.

    The wider of a fixed band and a share of the post-entry high-low range. The live grader and the
    strategy lab both call this, so the lab tunes against exactly the rule the bot is judged by.
    """
    return max(Decimal(str(tolerance)), Decimal(str(range_fraction)) * (high - low) / extreme * 100)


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
                favorable_extreme=Decimal(record["favorable_extreme"]) if record.get("favorable_extreme") else None,
                last_sample_price=Decimal(record["last_sample_price"]) if record.get("last_sample_price") else None,
                last_sample_time=record.get("last_sample_time"),
                reversal_samples=int(record.get("reversal_samples", 0)),
                opened_day=record.get("opened_day"),
                overnight_hold=record.get("overnight_hold") is True,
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
                    "favorable_extreme": str(plan.favorable_extreme) if plan.favorable_extreme else None,
                    "last_sample_price": str(plan.last_sample_price) if plan.last_sample_price else None,
                    "last_sample_time": plan.last_sample_time,
                    "reversal_samples": plan.reversal_samples,
                    "opened_day": plan.opened_day,
                    "overnight_hold": plan.overnight_hold,
                }
                for symbol, plan in plans.items()
            }
        }
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def clear(self, symbol: str, plans: dict[str, ExitPlan]) -> None:
        """Drop one symbol's plan and persist the rest."""
        plans.pop(symbol, None)
        self.save(plans)


def _validate_top_movers(section: Any, trades: list[dict[str, Any]]) -> None:
    """Strictly check the persistent Top Gainer/Loser review section."""
    if not isinstance(section, dict) or type(section.get("trade_offset")) is not int \
            or not 0 <= section["trade_offset"] <= len(trades):
        raise ValueError("invalid top mover epoch")
    results = section.get("results")
    if not isinstance(results, dict):
        raise ValueError("invalid top mover results")
    eligible = {trade["trade_id"] for trade in trades[section["trade_offset"]:]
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
        self.data = {
            "version": 1, "account_id": account_id, "trades": [], "reviews": [],
            "active": {}, "orders": {}, "fills": {}, "adaptive": {},
            "reviewed_count": 0, "paused": False, "take_profit_sessions": {},
            "fallback_reviews": [],
            "profit_reserve_usd": "0.00", "review_archives": [], "daily_reviews": None,
            "allocation": None,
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
                refinements = self.data["execution_refinements"]
                if not isinstance(refinements, dict) or not isinstance(refinements.get("history"), list) or not isinstance(refinements.get("rejected"), list):
                    raise ValueError("invalid execution refinement history")
                active_refinement = refinements.get("active")
                if active_refinement is not None:
                    bounds = {"max_limit_slippage_percent": (0.1, 0.5), "entry_chase_polls": (1, 4), "exit_chase_polls": (1, 4)}
                    for group in ("parameters", "previous"):
                        values = active_refinement[group]
                        if not isinstance(values, dict) or set(values) != set(bounds) or any(
                            type(value) not in (int, float) or not Decimal(str(value)).is_finite()
                            or not bounds[key][0] <= value <= bounds[key][1] for key, value in values.items()
                        ):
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
                    if type(allocation.get("quantity")) is not int or not 1 <= allocation["quantity"] <= 199_999:
                        raise ValueError("invalid allocation quantity")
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
                    if order["role"] == "PROTECTION" and (
                        order.get("order_type") != "STOP" or order["side"] == "SHORT"
                        or order.get("trading_session") != "CORE" or order.get("time_in_force") != "GTC"
                        or not Decimal(str(order.get("stop_price"))).is_finite() or Decimal(order["stop_price"]) <= 0
                    ):
                        raise ValueError("invalid protective stop")
                for trade in list(loaded["active"].values()) + loaded["trades"]:
                    if not isinstance(trade, dict) or trade["direction"] not in ("long", "short"):
                        raise ValueError("invalid trade")
                    if any(name in trade and type(trade[name]) is not bool for name in ("fallback", "daily_peak", "overnight_hold")):
                        raise ValueError("invalid strategy attribution")
                    if not isinstance(trade["entry_quantity"], int) or not isinstance(trade["exit_quantity"], int) or not 0 <= trade["exit_quantity"] <= trade["entry_quantity"] or trade["entry_quantity"] <= 0:
                        raise ValueError("invalid trade quantities")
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
                    if not isinstance(daily.get("peak_results"), dict):
                        raise ValueError("invalid peak results")
                    eligible_ids = {trade["trade_id"] for trade in loaded["trades"][daily["trade_offset"]:] + list(loaded["active"].values()) if trade.get("daily_peak")}
                    if not set(daily["peak_results"]) <= eligible_ids:
                        raise ValueError("invalid graded trade IDs")
                    for result in daily["peak_results"].values():
                        if not isinstance(result, dict) or type(result.get("win")) is not bool or result.get("strategy") not in ("main", "fallback"):
                            raise ValueError("invalid peak result")
                    for strategy in ("main", "fallback"):
                        history = daily.get(strategy)
                        if not isinstance(history, list) or any(
                            not isinstance(review, dict) or type(review.get("wins")) is not int
                            or not 0 <= review["wins"] <= 5 or review.get("through_trade") != (index + 1) * 5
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
                if self.data["top_movers"] is not None:
                    _validate_top_movers(self.data["top_movers"], loaded["trades"])
            except (OSError, ValueError, TypeError, KeyError, InvalidOperation) as error:
                raise RuntimeError("Equity performance ledger unreadable or belongs to another account; reconcile before startup") from error
        else:
            self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        temp.write_text(json.dumps(self.data, indent=2) + "\n", encoding="utf-8")
        temp.replace(self.path)

    def key(self, order: PaperOrder) -> str:
        return order.client_order_id or str(order.order_id)

    def start_daily_reviews(self, now: datetime) -> None:
        """Start the current strategy epoch once: archive every older review and begin the loggers clean."""
        previous = self.data["daily_reviews"]
        if previous is not None and previous.get("strategy") == STRATEGY_EPOCH:
            return
        self.data["review_archives"].append({
            "archived_at": now.isoformat(), "reviews": self.data["reviews"],
            "fallback_reviews": self.data["fallback_reviews"], "adaptive": self.data["adaptive"],
            "loss_adaptive": self.data["loss_adaptive"],
            "loss_refinement_history": self.data["loss_refinement_history"],
            "take_profit_sessions": self.data["take_profit_sessions"],
            "daily_reviews": previous, "top_movers": self.data["top_movers"],
            "profit_reserve_usd": self.data["profit_reserve_usd"],
            "execution_refinement": self.data["execution_refinements"]["active"],
            "paused": self.data["paused"], "pause_reason": self.data.get("pause_reason"),
        })
        self.data["daily_reviews"] = {
            "strategy": STRATEGY_EPOCH,
            "started_at": now.isoformat(), "trade_offset": len(self.data["trades"]),
            "main": [], "fallback": [], "peak_results": {},
        }
        self.data["reviews"] = []
        self.data["fallback_reviews"] = []
        self.data["adaptive"] = {}
        # Gate tightening learned under another strategy does not describe this one.
        self.data["loss_adaptive"] = {}
        self.data["loss_refinement_history"] = []
        self.data["top_movers"] = None
        self.data["profit_reserve_usd"] = "0.00"
        self.data["execution_refinements"]["active"] = None
        self.data["take_profit_sessions"] = {}
        self.data["reviewed_count"] = len(self.data["trades"])
        if self.data.get("pause_reason") in LIMIT_PAUSE_REASONS:
            self.data["paused"] = False
            self.data.pop("pause_reason", None)
        self.save()

    @property
    def recovery_ids(self) -> frozenset[str]:
        return frozenset(self.data["orders"])

    def track_order(self, order: PaperOrder, role: str, *, fallback: bool = False,
                    chase_anchor: Decimal | None = None, overnight_hold: bool = False) -> None:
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
            if role == "ENTRY" and fallback:
                self.data["orders"][key]["fallback"] = True
            if role == "ENTRY" and overnight_hold and order.side.value == "BUY":
                self.data["orders"][key]["overnight_hold"] = True
            self.save()

    def record_fill(self, order: PaperOrder, role: str, now: datetime) -> None:
        key = self.key(order)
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
                if self.data["orders"].get(key, {}).get("overnight_hold") is True:
                    trade["overnight_hold"] = True
                if self.data["daily_reviews"] is not None:
                    trade["daily_peak"] = True
                    if "strategy" in self.data["daily_reviews"]:
                        trade["strategy"] = self.data["daily_reviews"]["strategy"]
                self.data["active"][order.symbol] = trade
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
            self.data["trades"].append(record)
            # A fallback trade holds to the close with no stop, so its losses never teach the main gates.
            if pnl < 0 and (self.data["daily_reviews"] is None or trade.get("fallback") is not True):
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
        while len(self.data["trades"]) - self.data["reviewed_count"] >= 5:
            start = self.data["reviewed_count"]
            window = self.data["trades"][start:start + 5]
            wins = sum(trade["outcome"] == "win" for trade in window)
            main = [trade for trade in window if trade.get("fallback") is not True]
            fallback = [trade for trade in window if trade.get("fallback") is True]
            changes = {}
            at_limits = False
            # Each tier answers for its own losses: main losses tighten the main gates, fallback losses
            # raise the fallback floors (see fallback_tightening_level).
            if wins < 4 and (not daily or any(trade["outcome"] != "win" for trade in main)):
                for name, (step, limit) in self._GATE_RULES.items():
                    current = self.data["adaptive"].get(name, min_confirmation if name == "min_confirmation_score" else getattr(config, name))
                    updated = min(current + step, limit) if step > 0 else max(current + step, limit)
                    if (step > 0 and updated > current) or (step < 0 and updated < current):
                        changes[name] = round(updated, 4)
                self.data["adaptive"].update(changes)
                if not changes:
                    at_limits = True
                    if not daily:
                        self.data["paused"] = True
                        self.data["pause_reason"] = "Four-of-five trade target missed at all tightening limits"
            review = {"through_trade": start + 5, "reviewed_at": now.isoformat(),
                      "wins": wins, "trades": 5, "target_wins": 4, "changes": changes,
                      "paused": self.data["paused"]}
            if daily:
                offset = self.data["daily_reviews"]["trade_offset"]
                review["realized_pnl_usd"] = str(sum((Decimal(trade["realized_pnl_usd"]) for trade in window), Decimal("0.00")))
                review["cumulative_pnl_usd"] = str(sum((Decimal(trade["realized_pnl_usd"]) for trade in self.data["trades"][offset:start + 5]), Decimal("0.00")))
                review.update({
                    "main_trades": len(main), "main_wins": sum(trade["outcome"] == "win" for trade in main),
                    "fallback_trades": len(fallback), "fallback_wins": sum(trade["outcome"] == "win" for trade in fallback),
                    "fallback_miss": wins < 4 and any(trade["outcome"] != "win" for trade in fallback),
                    "at_limits": at_limits,
                })
            self.data["reviews"].append(review)
            if daily:
                review["fallback_level"] = self.fallback_tightening_level
            self.data["reviewed_count"] += 5
            reviews.append(review)
        if completed and not daily:
            reviews.extend(self._review_fallback(now))
        if completed or reviews or self.data["paused"] or recovered_fill_pause:
            self.save()
        return completed, reviews

    @property
    def fallback_tightening_level(self) -> int:
        """Persistent 0-4 raise of the fallback's loose floors: one level per missed win-rate review it lost trades in."""
        if self.data["daily_reviews"] is not None:
            return min(4, sum(review.get("fallback_miss") is True for review in self.data["reviews"]))
        return min(4, sum(review["wins"] < 4 for review in self.data["fallback_reviews"]))

    def peak_tightening_level(self, strategy: str) -> int:
        daily = self.data["daily_reviews"]
        return min(4, sum(review["wins"] < 4 for review in daily[strategy])) if daily else 0

    def grade_peak(self, trade: dict[str, Any], now: datetime, high: Decimal,
                   low: Decimal, tolerance: float, range_fraction: float = 0.0) -> list[dict[str, Any]]:
        """Grade one main trade's exit against the extreme reached after entry.

        A win is an on-time exit within `tolerance` percent of the high (long) or low (short), or inside
        `range_fraction` of the post-entry high-low range of it, whichever band is wider. A fallback
        trade holds to the closing minute by design and is not a peak study.
        """
        daily = self.data["daily_reviews"]
        if daily is None or not self._is_main_peak_trade(trade) or trade["trade_id"] in daily["peak_results"]:
            return []
        opened = datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN)
        closed = datetime.fromisoformat(trade.get("last_exit_fill_at", trade["closed_at"])).astimezone(EASTERN)
        session = get_trading_session(opened.date())
        if session is None or now.astimezone(EASTERN) < session.market_close:
            return []
        if any(not value.is_finite() or value <= 0 for value in (high, low)) or low > high:
            return []
        exit_price = Decimal(trade["exit_average_price"])
        on_time = closed < session.exit_time
        if on_time and not low <= exit_price <= high:
            return []
        extreme = low if trade["direction"] == "short" else high
        distance = abs(exit_price - extreme) / extreme * 100
        allowed = peak_allowed_percent(extreme, high, low, tolerance, range_fraction)
        daily["peak_results"][trade["trade_id"]] = {
            "strategy": "main", "win": on_time and distance <= allowed, "on_time": on_time,
            "high": str(high), "low": str(low), "exit_price": str(exit_price),
            "distance_percent": str(distance), "allowed_percent": str(allowed.quantize(Decimal("0.0001"))),
            "graded_at": now.isoformat(),
        }
        return self._peak_reviews("main", now, tolerance)

    def record_missed_peak(self, trade: dict[str, Any], now: datetime, tolerance: float) -> list[dict[str, Any]]:
        daily = self.data["daily_reviews"]
        if daily is None or not self._is_main_peak_trade(trade) or trade["trade_id"] in daily["peak_results"]:
            return []
        session = get_trading_session(datetime.fromisoformat(trade["opened_at"]).astimezone(EASTERN).date())
        if session is None or now < session.exit_time or trade["exit_quantity"] >= trade["entry_quantity"]:
            return []
        trade["peak_window_missed"] = True
        daily["peak_results"][trade["trade_id"]] = {
            "strategy": "main", "win": False, "on_time": False, "reason": "unclosed_at_cutoff",
            "graded_at": now.isoformat(),
        }
        return self._peak_reviews("main", now, tolerance)

    def _peak_reviews(self, strategy: str, now: datetime, tolerance: float) -> list[dict[str, Any]]:
        daily = self.data["daily_reviews"]
        reviews = []
        eligible = sorted(
            (item for item in self.data["trades"][daily["trade_offset"]:] + list(self.data["active"].values())
             if item.get("daily_peak") and ("fallback" if item.get("fallback") else "main") == strategy),
            key=lambda item: (item["opened_at"], item["trade_id"]),
        )
        start = len(daily[strategy]) * 5
        while len(eligible) - start >= 5:
            window = eligible[start:start + 5]
            if any(item["trade_id"] not in daily["peak_results"] for item in window):
                break
            wins = sum(daily["peak_results"][item["trade_id"]]["win"] for item in window)
            review = {"strategy": strategy, "wins": wins, "trades": 5, "target_wins": 4,
                      "through_trade": start + 5, "reviewed_at": now.isoformat(),
                      "tightening_level": min(4, self.peak_tightening_level(strategy) + (wins < 4)),
                      "tolerance_percent": tolerance,
                      "misses": [
                          {"symbol": item["symbol"], "direction": item["direction"],
                           **{key: daily["peak_results"][item["trade_id"]].get(key)
                              for key in ("distance_percent", "allowed_percent", "on_time", "reason")}}
                          for item in window if not daily["peak_results"][item["trade_id"]]["win"]
                      ]}
            daily[strategy].append(review)
            reviews.append(review)
            start += 5
        self.save()
        return reviews

    # --- Top Gainer / Top Loser reviews (main strategy only) -----------------------

    @staticmethod
    def _is_main_peak_trade(trade: dict[str, Any]) -> bool:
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
        self.save()
        return section

    def top_mover_trades(self) -> list[dict[str, Any]]:
        section = self.data.get("top_movers")
        if section is None:
            return []
        return [trade for trade in self.data["trades"][section["trade_offset"]:] if self._is_main_peak_trade(trade)]

    def top_mover_pending(self) -> list[dict[str, Any]]:
        section = self.data.get("top_movers")
        if section is None:
            return []
        return [trade for trade in self.top_mover_trades() if trade["trade_id"] not in section["results"]]

    def top_mover_level(self, kind: str) -> int:
        """Persistent tightening level 0-4: missed 4/5 reviews, never below the research floor."""
        from .topmovers import review_level

        section = self.data.get("top_movers")
        if section is None:
            return 0
        return max(review_level(section[kind]), section["research_floor"][kind])

    def record_top_mover(self, trade: dict[str, Any], result: dict[str, Any], now: datetime) -> list[dict[str, Any]]:
        """Store one trade's list placement (or unavailability) and run any due 5-trade reviews."""
        section = self.data["top_movers"]
        if trade["trade_id"] in section["results"] or not self._is_main_peak_trade(trade):
            return []
        from .topmovers import trade_day

        section["results"][trade["trade_id"]] = {
            **result, "symbol": trade["symbol"], "direction": trade["direction"],
            "day": trade_day(trade).isoformat(), "graded_at": now.isoformat(),
        }
        reviews = self._review_top_movers(now)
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
        """Research can only raise (never lower) a persistent minimum level."""
        from .topmovers import MAX_LEVEL

        section = self.ensure_top_movers(now)
        level = max(0, min(MAX_LEVEL, int(level)))
        if level <= section["research_floor"][kind]:
            return False
        section["floor_history"].append({"kind": kind, "from": section["research_floor"][kind], "to": level,
                                         "raised_at": now.isoformat(), "source": source})
        section["research_floor"][kind] = level
        self.save()
        return True

    def _review_fallback(self, now: datetime) -> list[dict[str, Any]]:
        history = self.data["fallback_reviews"]
        trades = [trade for trade in self.data["trades"] if trade.get("fallback") is True]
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
            history.append(review)
            new_reviews.append(review)
        return new_reviews

    _GATE_RULES = {
        "min_relative_volume": (0.25, 5.0), "min_signals_present": (1, 4),
        "max_spread_percent": (-0.1, 0.3), "min_confirmation_score": (0.03, 0.90),
    }

    def _refine_after_loss(self, trade: dict[str, Any], now: datetime, config: BotConfig,
                           min_confirmation: float) -> dict[str, Any]:
        """Tighten entry gates one bounded step after every losing main trade; survives restarts.

        At the limits the daily strategy keeps trading on the tightest gates (the fallback still
        guarantees the day's trade) rather than pausing; the legacy strategy pauses for review.
        """
        gates = self.data["loss_adaptive"]
        changes = {}
        for name, (step, limit) in self._GATE_RULES.items():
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
