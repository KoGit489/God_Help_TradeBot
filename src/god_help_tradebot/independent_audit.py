"""Read-only cross-checks of the paper contract.

Deliberately separate from the monitor, paper simulator, replay cache, scoring
and promotion code. Reconstruct from raw records. Never initiate broker reads
or repairs here. No IDs, credentials, raw rows or error strings in the report.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_EVEN
import json
from pathlib import Path
from time import monotonic

from .config import STRATEGY_EPOCH
from .schedule import EASTERN, get_trading_session

_ERRORS = (ArithmeticError, LookupError, ValueError, TypeError, AttributeError, RuntimeError, OSError)
_CENT = Decimal("0.01")
_FEE = Decimal("0.005")  # per share, per leg, in the fallback review
_MAX_ENTRY = 199_999  # Per submitted order, never a cap on cumulative priced fills.


def _issue(code, detail, severity="critical"):
    return {"code": code, "severity": severity, "detail": detail}


def _amount(raw):
    value = Decimal(str(raw))
    if not value.is_finite() or abs(value) > 10**20:
        raise ValueError("invalid amount")
    return value


def _qty(q, minimum=0):
    if type(q) is not int or not minimum <= q <= 10**12:
        raise ValueError("invalid shares")
    return q


def _stamp(raw):
    t = raw if isinstance(raw, datetime) else datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if t.utcoffset() is None:
        raise ValueError("undated evidence")
    return t.astimezone(EASTERN)


def _sign(trade):
    if type(trade.get("fallback", False)) is not bool:
        raise ValueError("unknown tier")
    return {"long": 1, "short": -1}[trade["direction"]]


def _target_stop(trade):
    return (4, 2) if trade.get("fallback") else (30, 10)


def _net(trade):
    return _amount(trade["realized_pnl_usd"]) - _FEE * (trade["entry_quantity"] + trade["exit_quantity"])


def check_trade(trade: dict, *, closed: bool = True) -> list[dict]:
    """Verify a single contemporary trade using only its quantities, totals and clocks."""
    issues = []
    try:
        bought, sold = _qty(trade["entry_quantity"], 1), _qty(trade["exit_quantity"])
        if sold > bought or (closed and sold != bought):
            raise ValueError("unbalanced")
    except _ERRORS:
        return [_issue("fill_quantity", "Entry and exit share counts do not reconcile")]
    try:
        entry, exit_value = _amount(trade["entry_notional"]), _amount(trade["exit_notional"])
        if entry <= 0 or exit_value < 0 or bool(exit_value) != bool(sold):
            raise ValueError("invalid fill totals")
        gross = _sign(trade) * (exit_value - entry)
        if closed:
            if _amount(trade["realized_pnl_usd"]) != gross.quantize(_CENT, rounding=ROUND_HALF_EVEN):
                issues.append(_issue("pnl_mismatch", "Settled gross P&L differs from signed fill totals"))
            if trade["outcome"] != ("win" if gross > 0 else "loss" if gross < 0 else "flat"):
                issues.append(_issue("outcome_mismatch", "Win/loss label conflicts with fill totals"))
            if (entry / bought != _amount(trade["entry_average_price"])
                    or exit_value / sold != _amount(trade["exit_average_price"])):
                issues.append(_issue("average_mismatch", "Reported average differs from notional per share"))
            if "diagnostic" in trade:
                diag = trade["diagnostic"]
                target, stop = _target_stop(trade)
                if (diag["realized_target"] is not (gross * 100 >= entry * target)
                        or diag["loss_beyond_stop"] is not (gross * 100 < -entry * stop)
                        or _amount(diag["net_pnl_usd"]) != _net(trade)):
                    issues.append(_issue("trade_diagnostic", "Whole-position target, stop or fee evidence differs"))
    except _ERRORS:
        issues.append(_issue("fill_amount", "Trade direction, amounts or outcome evidence invalid"))
    try:
        opened = _stamp(trade["opened_at"])
        session = get_trading_session(opened.date())
        if session is None or not session.market_open <= opened < session.market_close:
            issues.append(_issue("entry_clock", "Entry observed outside regular hours", "warning"))
        if closed:
            end = _stamp(trade["closed_at"])
            last = _stamp(trade.get("last_exit_fill_at", end))
            if not opened <= last <= end:
                raise ValueError("inconsistent clocks")
            if session and last >= session.market_close:
                # These are observation clocks. A late observation need not be a late execution.
                issues.append(_issue("late_exit", "Last closing fill observed after session end", "warning"))
            if session and trade.get("exit_trigger") in ("closing_minute", "eod_flatten") and last < session.exit_time:
                issues.append(_issue("early_flatten", "Closing-minute exit recorded before deadline", "warning"))
    except _ERRORS:
        issues.append(_issue("trade_clock", "Trade times missing or inconsistent", "warning"))
    return issues


def _price(basis, pct, sign):
    raw = basis * (100 + sign * pct) / 100
    return raw.quantize(_CENT if raw >= 1 else Decimal("0.0001"),
                        rounding=ROUND_CEILING if sign > 0 else ROUND_FLOOR)


def check_protection(trade: dict, orders: dict, fills: dict) -> list[dict]:
    """Audit recorded protective intents. A live acknowledgement is checked separately."""
    issues = []
    try:
        sign = _sign(trade)
        target, stop = _target_stop(trade)
        held = _qty(trade["entry_quantity"], 1) - _qty(trade["exit_quantity"])
        coverage = Counter()
        cost = Decimal(0)
        pairs = defaultdict(dict)
        for key, order in orders.items():
            if order["role"] != "PROTECTION" or order["symbol"] != trade["symbol"]:
                continue
            take = order.get("leg") == "take_profit"
            remaining = _qty(order["quantity"], 1) - _qty(fills.get(key, {}).get("quantity", 0))
            if order["side"] != ("SELL" if sign > 0 else "BUY"):
                issues.append(_issue("protection_side", "Protective order does not close the recorded direction"))
            if (remaining <= 0 or order.get("leg") not in (None, "take_profit", "stop_loss")
                    or order["order_type"] != ("LIMIT" if take else "STOP")
                    or order["trading_session"] != "CORE" or order["time_in_force"] != "GTC"):
                issues.append(_issue("protection_terms", "Protective instruction violates regular-session terms"))
            basis = _amount(order["basis"])
            actual = _amount(order["limit_price"] if take else order["stop_price"])
            if actual <= 0 or basis <= 0 or actual != _price(basis, target if take else -stop, sign):
                issues.append(_issue("protection_price", "Per-fill stop or target differs from the required tick"))
            if order.get("leg"):
                combo = order.get("combo_id")
                if not combo or take in pairs[combo]:
                    issues.append(_issue("protection_pair", "Missing or repeated leg identifier"))
                pairs[combo][take] = remaining, basis
            coverage[take] += remaining
            if not take:
                cost += remaining * basis
        if any(True in pair and pair.get(False) != pair[True] for pair in pairs.values()):
            issues.append(_issue("protection_pair", "Target and stop must share a quantity, basis and group"))
        if coverage[False] != held:
            issues.append(_issue("stop_coverage", "Stop shares and remaining position disagree"))
        elif not trade["exit_quantity"] and abs(cost - _amount(trade["entry_notional"])) > Decimal("0.000001"):
            issues.append(_issue("protection_basis", "Stop bases do not reconstruct the entry cost", "warning"))
        if coverage[True] != held:
            # On a refused bracket a plain stop and software target are deliberate.
            issues.append(_issue("target_coverage", "Broker target coverage differs from shares held",
                                 "warning" if coverage[True] < held else "critical"))
    except _ERRORS:
        issues.append(_issue("protection_invalid", "Protective records cannot be verified"))
    return issues


def _window(when, session, fallback):
    if not session or not session.market_open <= when < session.exit_time:
        return False
    elapsed = when - session.market_open
    # Outer bound includes the two-minute extension after a share refusal.
    return elapsed >= timedelta(minutes=15) if fallback else elapsed < timedelta(minutes=5)


def _usage(trade, intent=None):
    """Report cumulative priced fills even if the campaign stopped before a late fill.

    Never infer initial capital from displayed shares, the order cap or the
    current balance. Pre-upgrade ledgers have no preserved starting budget.
    """
    result = dict(filled_shares=None, filled_chunks=None, utilization_pct=None, budget_status="unknown")
    try:
        result["filled_shares"] = _qty(trade["entry_quantity"], 1)
        if "entry_chunks" in trade:
            chunks = _qty(trade["entry_chunks"], 1)
            if chunks > result["filled_shares"]:
                raise ValueError("impossible fill count")
            result["filled_chunks"] = chunks
        if "allocation_budget_usd" not in trade and not intent:
            return result
        initial = _amount(trade.get("allocation_budget_usd", (intent or {}).get("budget")))
        priced = _amount(trade["entry_notional"])
        if initial <= 0 or priced <= 0 or intent and initial != _amount(intent["budget"]):
            raise ValueError("unverified allocation basis")
        result.update(utilization_pct=float((100 * priced / initial).quantize(Decimal("0.0001"))),
                      budget_status="overrun" if priced > initial else "within_budget")
    except _ERRORS:
        result["budget_status"] = "invalid"
    return result


def _report_usage(trade, metrics, issues, intent=None, *, active=False):
    usage = _usage(trade, intent)
    metrics["active_allocation" if active else "last_allocation"] = usage
    if usage["budget_status"] == "invalid":
        issues.append(_issue("allocation_evidence", "Inconsistent entry count or recorded starting budget", "warning"))
    elif usage["budget_status"] == "overrun":
        issues.append(_issue("allocation_overrun", "Actual entry cost exceeds starting campaign budget", "warning"))


def _check_allocation(ledger, now, metrics):
    intent = ledger.get("allocation")
    if intent is None:
        metrics["allocation"] = "no_current_campaign"
        return []
    metrics["allocation"] = "unverified"
    try:
        symbol, side = intent["symbol"], intent["side"]
        amount = _amount(intent["budget"])
        shares = _qty(intent["quantity"], 1)
        if shares > _MAX_ENTRY or _qty(intent.get("chunk_limit", _MAX_ENTRY), 1) > _MAX_ENTRY:
            raise ValueError("invalid order size or cap")
        if amount <= 0 or side not in ("BUY", "SHORT") or type(intent["fallback"]) is not bool:
            raise ValueError("invalid campaign")
        started = _stamp(intent["started_at"])
        session = get_trading_session(started.date())
        if (not _window(started, session, intent["fallback"]) or started > now
                or (not intent["fallback"] and started >= session.market_open + timedelta(minutes=3)
                    and intent.get("entry_reduced") is not True)):
            return [_issue("allocation_window", "Allocation started outside its permitted window")]
        tracked = ledger["orders"].get(intent["key"])
        fill = ledger["fills"].get(intent["key"])
        if tracked:
            if (tracked["symbol"] != symbol or tracked["side"] != side or tracked["role"] != "ENTRY"
                    or tracked["quantity"] != shares or tracked.get("fallback", False) is not intent["fallback"]):
                raise ValueError("order mismatch")
        elif not fill or not 0 < fill["quantity"] <= shares:
            return [_issue("allocation_unverified", "Campaign lacks current order or fill checkpoint", "warning")]
        trade = ledger["active"].get(symbol)
        if trade:
            if trade.get("fallback", False) is not intent["fallback"] or _sign(trade) != (1 if side == "BUY" else -1):
                raise ValueError("direction mismatch")
            if "allocation_budget_usd" in trade and _amount(trade["allocation_budget_usd"]) != amount:
                raise ValueError("campaign budget changed")
            if _amount(trade["entry_notional"]) > amount:
                return [_issue("allocation_overrun", "Actual entry cost exceeds starting campaign budget", "warning")]
        # Market fills, displayed depth and whole-share residuals cannot prove
        # that every dollar could be spent. Only check the documented intent.
        metrics["allocation"] = "consistent_intent"
        return []
    except _ERRORS:
        return [_issue("allocation_mismatch", "Allocation does not reconcile to the planned trade")]


def _account(ledger, broker, now, metrics):
    active, orders, fills = ledger["active"], ledger["orders"], ledger["fills"]
    issues = []
    recent = False
    if broker is not None:
        try:
            recent = 0 <= (now - _stamp(broker["asof"])).total_seconds() <= 90
        except _ERRORS:
            pass
    metrics.update(broker_fresh=recent, position_check="unknown", fill_checks=0, stop_checks=0)
    transition = recent and broker.get("transition", False) is True
    if not recent or transition:
        issues.append(_issue("broker_pending" if transition else "broker_unavailable",
                             "Position and fill comparison requires a fresh settled snapshot",
                             "warning" if active or orders else "info"))
    if ledger.get("paused") or ledger.get("submission_uncertain"):
        issues.append(_issue("reconciliation_required", "Ledger paused or submission unresolved"))
    if len(active) > 1:
        issues.append(_issue("multiple_positions", "More than one active trade in the paper ledger"))
    expected = {}
    for symbol, trade in active.items():
        if symbol != trade["symbol"]:
            issues.append(_issue("trade_identity", "Active symbol disagrees with the trade record"))
        intent = ledger.get("allocation")
        _report_usage(trade, metrics, issues, intent if intent and intent["symbol"] == symbol else None, active=True)
        issues.extend(check_trade(trade, closed=False))
        held = _sign(trade) * (_qty(trade["entry_quantity"], 1) - _qty(trade["exit_quantity"]))
        if not held:
            continue
        expected[symbol] = held
        session = get_trading_session(_stamp(trade["opened_at"]).date())
        if session and now >= session.market_close:
            issues.append(_issue("position_overdue", "Ledger still shows exposure after market close"))
        closing = any(o["role"] == "EXIT" and o["symbol"] == symbol for o in orders.values())
        if closing or transition:
            issues.append(_issue("coverage_pending", "Protection transitioning, recheck after reconciliation", "info"))
        elif trade.get("strategy") == STRATEGY_EPOCH:
            issues.extend(check_protection(trade, orders, fills))
    exits = Counter()
    for key, row in orders.items():
        symbol = row["symbol"]
        total = _qty(row["quantity"], 1)
        filled = _qty(fills.get(key, {}).get("quantity", 0))
        if filled > total or row["role"] not in ("ENTRY", "EXIT", "PROTECTION"):
            issues.append(_issue("order_terms", "Order type or remaining quantity invalid"))
        if row["role"] == "ENTRY":
            if total > _MAX_ENTRY or row["side"] not in ("BUY", "SHORT") or row["order_type"] != "MARKET":
                issues.append(_issue("entry_terms", "Invalid market entry side, type or order quantity"))
        elif row["role"] == "EXIT":
            exits[symbol] += total - filled
            held = expected.get(symbol, 0)
            if (exits[symbol] > abs(held) or row["side"] != ("BUY" if held < 0 else "SELL")
                    or row["order_type"] != "MARKET"):
                issues.append(_issue("exit_terms", "Market exit conflicts with remaining exposure"))
        elif row["role"] == "PROTECTION" and symbol not in expected:
            issues.append(_issue("orphan_protection", "Protective intent remains without shares", "warning"))
    if not recent or transition:
        return issues

    positions = {k: _qty(v, -10**12) for k, v in broker["positions"].items() if v != 0 or type(v) is not int}
    metrics["position_check"] = "matched" if positions == expected else "mismatch"
    if expected != positions:
        issues.append(_issue("position_mismatch", "Signed broker position differs from priced ledger exposure"))
    remote = broker.get("orders")
    if remote is None:
        if orders:
            issues.append(_issue("broker_orders_unverified", "No current broker order observations", "warning"))
        return issues
    for key, row in orders.items():
        if row["role"] == "PROTECTION" and row.get("leg") != "take_profit":
            if remote.get(key, {}).get("status") not in ("SUBMITTED", "PARTIAL_FILLED"):
                issues.append(_issue("stop_unverified", "Broker has not confirmed the working stop"))
            else:
                metrics["stop_checks"] += 1
        if key not in remote:
            issues.append(_issue("order_unverified", "Tracked order missing in broker observations", "warning"))
        elif any(remote[key][field] != row[field] for field in ("symbol", "side", "quantity")):
            issues.append(_issue("order_mismatch", "Observed order terms conflict with recorded intent"))
    for key, row in remote.items():
        if key not in orders and row.get("status") in ("SUBMITTED", "PARTIAL_FILLED"):
            issues.append(_issue("untracked_order", "Broker reports a working order outside the ledger"))
        qty = _qty(row["filled_quantity"])
        if qty == 0 and key not in fills:
            continue
        if not qty or qty > _qty(row["quantity"], 1) or qty != fills.get(key, {}).get("quantity"):
            issues.append(_issue("fill_mismatch", "Cumulative broker and ledger share counts differ"))
        elif row.get("fill_price") is None:
            issues.append(_issue("fill_unpriced", "Broker fill lacks a price"))
        elif (_amount(row["fill_price"]) <= 0
              or _amount(row["fill_price"]) * qty != _amount(fills[key]["notional"])):
            issues.append(_issue("fill_mismatch", "Broker fill times shares differs from ledger notional"))
        else:
            metrics["fill_checks"] += 1
    return issues


def _cohort(trades, section):
    offset = _qty(section["trade_offset"])
    if offset > len(trades):
        raise ValueError("bad trade offset")
    carried = set(section.get("carried_trade_ids", []))
    return [trade for i, trade in enumerate(trades)
            if trade.get("strategy") == STRATEGY_EPOCH and (i >= offset or trade["trade_id"] in carried)]


def _check_totals(ledger, metrics):
    """Checkpoint keys outlive an order. Verify turnover, without guessing trade IDs."""
    metrics["checkpoint_totals"] = "unverified"
    rows = ledger["trades"] + list(ledger["active"].values())
    mixed = any(row.get("strategy") != STRATEGY_EPOCH for row in rows)
    # Earlier epochs may lack full notional records or fill checkpoints.
    if mixed and any(not {"entry_quantity", "exit_quantity", "entry_notional", "exit_notional"} <= row.keys()
                     for row in rows):
        metrics["checkpoint_totals"] = "mixed_epochs"
        return []
    filled = sum(_qty(f["quantity"]) for f in ledger["fills"].values())
    turnover = sum(_amount(f["notional"]) for f in ledger["fills"].values())
    shares = sum(t["entry_quantity"] + t["exit_quantity"] for t in rows)
    total = sum(_amount(t["entry_notional"]) + _amount(t["exit_notional"]) for t in rows)
    if filled != shares or turnover != total:
        if mixed:
            metrics["checkpoint_totals"] = "mixed_epochs"
            return []
        metrics["checkpoint_totals"] = "mismatch"
        return [_issue("checkpoint_mismatch", "Cumulative fill checkpoints differ from recorded turnover")]
    metrics["checkpoint_totals"] = "matched"
    return []


def _reviews(ledger, cohort, now, metrics):
    """Recalculate expected four-logger batches without calling the live graders."""
    issues = []
    fallback = {}
    for row in cohort:
        if row.get("fallback") is True and row.get("promotion_eligible", True) is True:
            fallback.setdefault(_stamp(row["opened_at"]).date(), row)
    section = ledger.get("top_movers") or {}
    main = [t for t in _cohort(ledger["trades"], section) if not t.get("fallback")] if section else [
        t for t in cohort if not t.get("fallback")]
    ranked = []
    waiting = unavailable = 0
    for trade in main:
        result = section.get("results", {}).get(trade["trade_id"])
        if result is None:
            waiting += 1
            if _stamp(trade["opened_at"]).date() < now.date():
                issues.append(_issue("missing_board", "Prior main trade still awaits final board grading", "warning"))
            continue
        if result["status"] != "graded":
            unavailable += 1
            continue
        rank = result["best_rank"]
        if (result["symbol"] != trade["symbol"] or result["direction"] != trade["direction"]
                or result["day"] != _stamp(trade["opened_at"]).date().isoformat()
                or result["on_list"] is not (rank is not None)
                or result["top3"] is not (rank is not None and _qty(rank, 1) <= 3)):
            issues.append(_issue("board_mismatch", "Saved rank conflicts with placement or trade", "warning"))
        if not waiting:  # Never bridge the earliest pending board.
            ranked.append(result)
    metrics.update(board_pending=waiting, board_unavailable=unavailable)
    loggers = metrics["loggers"] = {}
    for name, rows, history, hit in (
        ("win_rate", cohort, ledger.get("reviews", []), lambda t: t["outcome"] == "win"),
        ("fallback", list(fallback.values()), ledger.get("fallback_reviews", []), lambda t: _net(t) > 0),
        ("top_mover", ranked, section.get("list", []), lambda t: t["on_list"] is True),
        ("top3_mover", ranked, section.get("top3", []), lambda t: t["top3"] is True),
    ):
        batches, pending = divmod(len(rows), 5)
        valid = len(history) == batches
        for index, result in enumerate(history[:batches]):
            group = rows[index * 5:index * 5 + 5]
            valid &= (result["through_trade"] == (index + 1) * 5 and result["wins"] == sum(map(hit, group))
                      and result["target_wins"] == 4 and result["trades"] == 5)
            if name == "fallback":
                valid &= _amount(result["net_pnl_usd"]) == sum(map(_net, group))
        loggers[name] = dict(samples=len(rows), batches=len(history), next_batch_samples=pending, consistent=valid)
        if not valid:
            issues.append(_issue("review_mismatch", f"{name} batches disagree with eligible observations", "warning"))
    return issues


def _depth(row, when, session):
    """Point-in-time independent check of a raw recorder book."""
    try:
        if any(row.get(k, False) is not False for k in ("synthetic", "inferred", "delayed")):
            return None
        stamp = _stamp(row["asof"])
        if not (session.market_open <= stamp <= _stamp(row.get("available_at", when)) <= when
                and (when - stamp).total_seconds() <= 30):
            return None
        bid, ask, last, size, offered = (_amount(row[k]) for k in ("bid", "ask", "last", "bid_volume", "ask_volume"))
        basis = row.get("reference_price_basis", "observed_trade")
        if (basis not in ("observed_trade", "webull_depth_midpoint_not_trade_price")
                or basis != "observed_trade" and last * 2 != bid + ask
                or not 0 < bid <= ask or last <= 0 or min(size, offered) < 1):
            return None
        return stamp, bid, ask, last, size, offered, basis
    except _ERRORS:
        return None


def _decision(row, when, session, gaps):
    """Reconcile the actual selection chain, separately from any simulated ranking."""
    trace = row["decision_trace"]
    choice = trace["entry"]
    if type(trace["version"]) is not int or trace["version"] != 1 or not isinstance(trace["stages"], list):
        raise ValueError("invalid decision")
    if choice is None:
        return None
    name, side, fallback = choice["symbol"], choice["side"], choice["fallback"]
    shares = _qty(choice["quantity"], 1)
    if side not in ("BUY", "SHORT") or type(fallback) is not bool:
        raise ValueError("invalid entry")
    allocation = row.get("allocation_check", False)
    if type(allocation) is not bool:
        raise ValueError("invalid allocation flag")
    book_at = None
    limited = False
    above_displayed = False
    if shares > _MAX_ENTRY:
        gaps.add("sizing_mismatch")
    prior = when - timedelta(seconds=120)
    last = None
    validated = False
    for check in trace["stages"]:
        stage, symbol, stamp = check["stage"], check["symbol"], _stamp(check["time"])
        if stage not in ("rank", "validate", "submit", "allocation") or not prior <= stamp <= when:
            raise ValueError("invalid chain")
        prior = stamp
        book = _depth(check["book"], stamp, session)
        if symbol == name and stage == ("allocation" if allocation else "validate"):
            validated |= bool(book and check["book"]["symbol"] == symbol)
        last = (stage, symbol, book)
    if not last or not last[2] or last[:2] != ("submit", name) or check["book"]["symbol"] != name or not validated:
        gaps.add("unverified_submission")
    else:
        if not _window(prior, session, fallback):
            gaps.add("submission_window")
        if [_depth(q, when, session) for q in row["quotes"] if q["symbol"] == name] != [last[2]]:
            gaps.add("submission_book_conflict")
        size = last[2][5 if side == "BUY" else 4]
        book_at = last[2][0]
        sizing = trace.get("sizing")
        # The old contract limited every order to the opposing touch. New
        # recordings retain the same book evidence without limiting requests.
        depth_capped = True if sizing is None else sizing.get("depth_capped", True)
        if type(depth_capped) is not bool:
            raise ValueError("invalid depth policy")
        above_displayed = shares > int(size)
        if depth_capped and above_displayed:
            gaps.add("submission_depth")
        if sizing is None:
            gaps.add("missing_sizing")
        else:
            cap = _qty(sizing["cap"], 1)
            bounds = _qty(sizing["planned"], 1), cap, _qty(sizing["affordable"], 1)
            planned = min(*bounds, _MAX_ENTRY)
            limit = min(int(size), planned) if depth_capped else planned
            limited = limit < planned
            if (not depth_capped and "displayed" not in sizing
                    or "displayed" in sizing and _qty(sizing["displayed"], 1) != int(size)):
                gaps.add("displayed_depth_mismatch")
            adjustment = _qty(sizing["distinct_adjustment"])
            if (cap > _MAX_ENTRY or not depth_capped and max(bounds) > _MAX_ENTRY
                    or sizing["headroom_ok"] is not True or sizing["full_allocation"] is not True
                    or _qty(sizing["sent"], 1) != shares or limit - adjustment != shares
                    or not depth_capped and not allocation and adjustment):
                gaps.add("sizing_mismatch")
            # The recorder retains just the last quantity refusal per ticker and side.
            # It cannot reconstruct a full history of retries or earlier polls.
            key = f"{name}:{side}"
            if not depth_capped and key in row.get("rejected_sizes", {}):
                rejected = _qty(row["rejected_sizes"][key], 2)
                if rejected > _MAX_ENTRY or cap != rejected // 2:
                    gaps.add("share_limit_retry")
    selected = [(r["symbol"], r["side"]) for r in trace.get("contenders", []) if r["status"] == "selected"]
    direction = "long" if side == "BUY" else "short"
    if selected and (name, direction) not in selected:
        gaps.add("selection_identity")
    return name, direction, fallback, shares, book_at, limited, above_displayed


def _scan(path, session, trades, deadline):
    """Inspect one day in a streaming pass with explicit CPU, row and byte limits."""
    day = session.session_date
    evidence = {"review_seed": False, "candidate_roster": False, "entry_depth": False,
                "decision_checks": 0, "submissions": 0, "submitted_shares": 0,
                "first_submitted_shares": None, "followup_submissions": 0, "followup_submitted_shares": 0,
                "depth_limited_submissions": 0, "above_displayed_submissions": 0,
                "trade_match": "unknown", "post_entry_depth": False, "closing_depth": False,
                "short_fill_observed": False, "rows": 0}
    trade = trades[0] if trades else None
    if trade:
        evidence["allocation"] = _usage(trade)
    gaps = set()
    if path.is_symlink() or not path.is_file():
        return evidence, ["missing_recording"]
    before = path.stat()
    if before.st_size > 256 * 1024**2:
        return evidence, ["scan_limit"]
    opened = _stamp(trade["opened_at"]) if trade else None
    roster, observed, first_decision, prior = set(), None, None, None
    seen_entries = set()
    primary = False
    matching = []
    required_shares = required_chunks = 0
    last_submit = None
    last_depth = None
    requests = {}
    with path.open("rb") as raw:
        while True:
            line = raw.readline(4 * 1024**2 + 1)
            if not line:
                break
            if (len(line) > 4 * 1024**2 or evidence["rows"] >= 150_000 or monotonic() > deadline
                    or raw.tell() > before.st_size):
                return evidence, ["scan_limit"]
            evidence["rows"] += 1
            try:
                row = json.loads(line)
                when = _stamp(row["time"])
                if when.date() != day:
                    continue
                if prior and prior > when:
                    gaps.add("record_clock")
                    continue
                prior = when
                if "review_seed" in row and not first_decision:
                    state = row["review_seed"]["ledger"]
                    if (state["daily_reviews"]["strategy"] == STRATEGY_EPOCH and not state["active"]
                            and not state["orders"] and not state["fills"] and not state.get("submission_uncertain")):
                        evidence["review_seed"] = True
                if row.get("snapshots"):
                    roster = {s["symbol"] for s in row["snapshots"] if 1 <= _amount(s["price"]) <= 20}
                    observed = when
                    evidence["candidate_roster"] |= bool(roster)
                if session.market_open <= when < session.market_close:
                    for quote in row.get("quotes", ()):
                        book = _depth(quote, when, session)
                        if not book:
                            continue
                        symbol = quote["symbol"]
                        if (symbol in roster and observed <= when <= observed + timedelta(seconds=120)
                                and all(1 <= value <= 20 for value in book[1:4])
                                and (_window(when, session, True) or when < session.market_open + timedelta(minutes=3))
                                and when < session.exit_time):
                            evidence["entry_depth"] = True
                        if trade and symbol == trade["symbol"] and book[0] > opened:
                            evidence["post_entry_depth"] = True
                            evidence["closing_depth"] |= book[0] >= session.exit_time
                if "selection_checks" in row:
                    # This terminates a discovery group. Hold-poll books must
                    # never be used to complete a missing selection quote.
                    roster.clear()
                    first_decision = first_decision or when
                    evidence["decision_checks"] += 1
                    if "decision_trace" not in row:
                        gaps.add("missing_trace")
                        continue
                    entry = _decision(row, when, session, gaps)
                    if entry:
                        symbol, direction, fallback, shares, book_at, limited, above_displayed = entry
                        key = when, symbol, direction, fallback, shares
                        if key in seen_entries:
                            gaps.add("repeated_submission")
                            continue
                        if len(seen_entries) >= 4096:
                            return evidence, ["scan_limit"]
                        seen_entries.add(key)
                        evidence["submissions"] += 1
                        evidence["submitted_shares"] += shares
                        evidence["depth_limited_submissions"] += int(limited)
                        evidence["above_displayed_submissions"] += int(above_displayed)
                        if row.get("allocation_check"):
                            evidence["followup_submissions"] += 1
                            evidence["followup_submitted_shares"] += shares
                            if last_submit != (symbol, direction, fallback):
                                gaps.add("allocation_identity")
                            if book_at and last_depth and book_at <= last_depth:
                                gaps.add("allocation_depth_reused")
                        elif evidence["first_submitted_shares"] is None:
                            evidence["first_submitted_shares"] = shares
                        last_submit, last_depth = (symbol, direction, fallback), book_at
                        if trade and (symbol, direction, fallback) == (
                                trade["symbol"], trade["direction"], trade.get("fallback", False)):
                            if when > _stamp(trade["closed_at"]) or row.get("allocation_check") and when < opened:
                                gaps.add("allocation_clock")
                                continue
                            if not row.get("allocation_check") and when <= opened:
                                primary = True
                            if (row.get("allocation_check") and matching
                                    and (row["decision_trace"].get("sizing") or {}).get("depth_capped") is False):
                                # Only an explicit continuation requires its immediate
                                # predecessor to be fully priced. A canceled initial
                                # attempt before a fresh pick need not have any fill.
                                required_shares += matching[-1]
                                required_chunks += 1
                            matching.append(shares)
                            if "short_request" in row and len(requests) < 1024:
                                requests[row["short_request"]["token"]] = shares
                if trade and "short_fill" in row:
                    fill = row["short_fill"]
                    if (fill["symbol"] == trade["symbol"]
                            and _qty(fill["quantity"], 1) <= requests.get(fill["token"], 0)):
                        evidence["short_fill_observed"] = True
            except _ERRORS:
                gaps.add("malformed_record")
    if before.st_mtime_ns != path.stat().st_mtime_ns:
        return evidence, ["recording_changed"]
    for key in ("review_seed", "candidate_roster", "entry_depth", "decision_checks"):
        if not evidence[key]:
            gaps.add("missing_" + key)
    if trade:
        # A partial or canceled order may leave submitted shares unfilled. The
        # largest k submitted slices bound what k distinct priced orders can fill.
        filled_chunks = evidence["allocation"]["filled_chunks"]
        possible = sum(sorted(matching, reverse=True)[:filled_chunks])
        consistent = primary and required_shares <= trade["entry_quantity"] <= possible
        minimum_chunks = required_chunks + int(trade["entry_quantity"] > required_shares)
        if filled_chunks is not None and not minimum_chunks <= filled_chunks <= len(matching):
            consistent = False
        evidence["trade_match"] = "matched" if consistent else "unverified"
        if evidence["trade_match"] != "matched":
            gaps.add("trade_unverified")
        if not evidence["post_entry_depth"]:
            gaps.add("missing_post_entry_depth")
        if trade.get("exit_trigger") == "closing_minute" and not evidence["closing_depth"]:
            gaps.add("missing_closing_depth")
        if trade["direction"] == "short" and not evidence["short_fill_observed"]:
            gaps.add("unverified_borrow")
    return evidence, sorted(gaps)


def _sessions(ledger, data, now, count, issues):
    daily = ledger.get("daily_reviews") or {}
    started = _stamp(daily["started_at"]) if daily.get("strategy") == STRATEGY_EPOCH else None
    trades = defaultdict(list)
    for row in ledger["trades"]:
        if row.get("strategy") == STRATEGY_EPOCH:
            trades[_stamp(row["opened_at"]).date()].append(row)
    reports = []
    deadline = monotonic() + 40
    for back in range(30):
        if len(reports) >= count:
            break
        day = now.date() - timedelta(days=back)
        session = get_trading_session(day)
        if not session or now < session.market_close + timedelta(minutes=5):
            continue
        current = bool(trades[day] or started and session.market_open >= started)
        filename = f"{day}.jsonl"
        evidence, gaps = _scan(data / filename, session, trades[day], deadline)
        health = data / "shadow" / "health" / filename
        if health.is_symlink() or health.exists():
            gaps.append("shadow_interruption")
        board = data / "top_movers" / f"{day}.json"
        if current and not trades[day]:
            gaps.append("no_settled_trade")
        if gaps:
            issues.append(_issue("session_evidence", f"{day} observation gaps: " + ", ".join(gaps),
                                 "warning" if current else "info"))
        reports.append(dict(day=day.isoformat(), current_epoch=current, complete_scan=not (
            {"scan_limit", "recording_changed", "missing_recording"} & set(gaps)),
            board_present=board.is_file() and not board.is_symlink(), trades=len(trades[day]), gaps=gaps, **evidence))
    return reports


def audit(ledger: dict, data: Path, now: datetime, *, broker: dict | None = None, session_days: int = 3) -> dict:
    """Audit raw paper records only. Pass session_days=0 for the frequent supervisor pulse.

    No missing observations are reconstructed. A clean result does not confer
    promotion eligibility or prove reproducibility in the execution simulator.
    """
    now = _stamp(now)
    if type(session_days) is not int or not 0 <= session_days <= 10:
        raise ValueError("session_days must be an integer from 0 through 10")
    issues, sessions = [], []
    metrics = {"session_days": 0, "sessions_with_gaps": 0, "broker_fresh": False,
               "reviewed_trades": 0, "active_trades": 0, "closed_trades": 0}
    trades = []
    try:
        trades = ledger["trades"]
        if not isinstance(trades, list) or not all(isinstance(ledger[k], dict) for k in ("orders", "fills", "active")):
            raise ValueError("invalid ledger shape")
        metrics.update(closed_trades=len(trades), active_trades=len(ledger["active"]))
        issues.extend(_check_allocation(ledger, now, metrics))
        issues.extend(_account(ledger, broker, now, metrics))
        issues.extend(_check_totals(ledger, metrics))
    except _ERRORS:
        issues.append(_issue("account_unverifiable", "Cannot reconcile the account records"))
    try:
        daily = ledger["daily_reviews"]
        if daily["strategy"] != STRATEGY_EPOCH:
            raise ValueError("other strategy")
        cohort = _cohort(trades, daily)
        metrics["reviewed_trades"] = len(cohort)
        if cohort:
            _report_usage(cohort[-1], metrics, issues)
        days = Counter()
        for trade in cohort:
            issues.extend(check_trade(trade))
            days[_stamp(trade["opened_at"]).date()] += 1
        for trade in ledger["active"].values():
            days[_stamp(trade["opened_at"]).date()] += 1
        if days and max(days.values()) > 1:
            issues.append(_issue("daily_limit", "Multiple priced trades opened within one market session"))
        issues.extend(_reviews(ledger, cohort, now, metrics))
    except _ERRORS:
        issues.append(_issue("review_unverifiable", "Unable to audit the current four review cohorts", "warning"))
    if session_days:
        try:
            sessions = _sessions(ledger, Path(data), now, session_days, issues)
            metrics["session_days"] = len(sessions)
            metrics["sessions_with_gaps"] = sum(bool(s["gaps"]) and s["current_epoch"] for s in sessions)
        except _ERRORS:
            issues.append(_issue("session_unverifiable", "Unable to verify the raw recorder observations", "warning"))
    distinct = {(row["code"], row["severity"], row["detail"]): row for row in issues}
    return {"asof": now.isoformat(), "issues": list(distinct.values()), "metrics": metrics,
            "sessions": sessions, "promotion_eligible": False}
