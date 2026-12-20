"""Deterministic, offline fault injection. No service, file writers, or broker client is constructed.

The oracle uses fixed paper requirements, integer cents and a known half day.
Saved recipes are pairs of a known fault and a seed, never an incident payload.
"""
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from random import Random
from types import SimpleNamespace

from .execution_evidence import observed_quote
from .paper import OrderSide, OrderStatus, OrderType, PaperBroker, Quote
from .placement import PlacementCooldown
from .schedule import EASTERN


TRADE_FAULTS = ("fill_quantity", "pnl_mismatch", "average_mismatch", "outcome_mismatch", "late_exit")
BRACKET_FAULTS = ("stop_coverage", "target_coverage", "protection_price", "protection_side", "compound_protection")
BOOK_FAULTS = ("stale_quote", "future_quote", "synthetic_quote", "missing_depth", "crossed_quote")
REJECTION_FAULTS = ("ambiguous_timeout", "misleading_502", "throttle")
PULSE_FAULTS = ("bot_stale", "future_pulse", "contract_drift", "protection_urgent")
REPAIR_FAULTS = ("request_during_close", "duplicate_request", "stale_request", "unknown_request")
RECOVERY_FAULTS = ("unrelated_worker", "stale_output", "migrating_failure", "loop_frozen")
FAULTS = (*TRADE_FAULTS, *BRACKET_FAULTS, *BOOK_FAULTS, *REJECTION_FAULTS,
          *PULSE_FAULTS, *REPAIR_FAULTS, *RECOVERY_FAULTS, "outage_on_retry", "over_cover", "position_response_error")
CONTROLS = ("valid_settlement", "valid_protection", "fresh_quote", "explicit_rejection",
            "paper_target", "paper_stop", "paper_close", "valid_pulse", "valid_request",
            "valid_recovery", "valid_progress")
RECIPES = FAULTS + CONTROLS


def _trade_fixture(seed):
    rng = Random(seed)
    # Cycle all main/fallback and long/short combinations in each group of four.
    fallback, short = bool(seed & 2), bool(seed & 1)
    quantity = rng.randint(2, 10000)
    entry = rng.randint(3, 90)
    direction = -1 if short else 1
    target = Decimal(entry * (100 + direction * (4 if fallback else 30))) / 100
    stop = Decimal(entry * (100 - direction * (2 if fallback else 10))) / 100
    price = target if rng.getrandbits(1) else stop
    pnl = direction * quantity * (price - entry)
    trade = dict(symbol="TEST", direction="short" if short else "long", fallback=fallback,
                 entry_quantity=quantity, exit_quantity=quantity, entry_notional=str(entry * quantity),
                 exit_notional=str(price * quantity), realized_pnl_usd=str(pnl),
                 entry_average_price=str(entry), exit_average_price=str(price),
                 outcome="win" if pnl > 0 else "loss", opened_at="2026-11-27T09:35:00-05:00",
                 closed_at="2026-11-27T12:50:00-05:00")
    return trade, quantity, entry, target, stop, short


def _audit(case, seed):
    from .independent_audit import check_trade, check_protection

    trade, qty, entry, target, stop, short = _trade_fixture(seed)
    if case in TRADE_FAULTS or case == "valid_settlement":
        if case == "fill_quantity":
            trade["exit_quantity"] -= 1
        elif case == "pnl_mismatch":
            trade["realized_pnl_usd"] = str(Decimal(trade["realized_pnl_usd"]) + 5)
        elif case == "average_mismatch":
            trade["entry_average_price"] = str(entry + 1)
        elif case == "outcome_mismatch":
            trade["outcome"] = "loss" if trade["outcome"] == "win" else "win"
        elif case == "late_exit":
            trade["closed_at"] = "2026-11-27T13:05:00-05:00"
        issues = check_trade(trade)
    else:
        trade.update(exit_quantity=0, exit_notional="0")
        for key in ("exit_average_price", "realized_pnl_usd", "outcome", "closed_at"):
            del trade[key]
        common = dict(role="PROTECTION", symbol="TEST", side="BUY" if short else "SELL",
                      quantity=qty, basis=str(entry), time_in_force="GTC", trading_session="CORE", combo_id="pair")
        orders = {"stop": dict(common, order_type="STOP", leg="stop_loss", stop_price=str(stop)),
                  "target": dict(common, order_type="LIMIT", leg="take_profit", limit_price=str(target))}
        if case == "stop_coverage":
            orders["stop"]["quantity"] -= 1
        elif case == "target_coverage":
            del orders["target"]
        elif case == "protection_price":
            orders["target"]["limit_price"] = str(target + 1)
        elif case == "protection_side":
            orders["stop"]["side"] = "SELL" if short else "BUY"
        elif case == "compound_protection":
            orders["stop"]["quantity"] -= 1
            orders["target"]["limit_price"] = str(target + 1)
            orders["stop"]["side"] = "SELL" if short else "BUY"
        issues = check_protection(trade, orders, {})
    codes = {issue["code"] for issue in issues}
    if case == "compound_protection":
        return {"stop_coverage", "protection_price", "protection_pair", "protection_side"} <= codes
    return not codes if case in CONTROLS else case in codes


def _settle(case, seed):
    _, qty, entry, target, stop, short = _trade_fixture(seed)
    account = PaperBroker(2_000_000)
    opening = OrderSide.SHORT if short else OrderSide.BUY
    closing = OrderSide.BUY if short else OrderSide.SELL
    account.submit_order("TEST", opening, qty, OrderType.MARKET)
    account.process_quote(Quote("TEST", *([Decimal(entry)] * 3)))
    split = 1 + seed % (qty - 1)
    for size in (split, qty - split):
        account.submit_position_bracket("TEST", closing, size, take_profit=target, stop_loss=stop)
    if case == "paper_close":
        for order in list(account.orders.values()):
            if order.status == OrderStatus.OPEN:
                account.cancel_order(order.order_id)
        account.submit_order("TEST", closing, qty, OrderType.MARKET)
        price = entry + Decimal("0.01")
    else:
        price = stop if case == "paper_stop" else target
    fills = account.process_quote(Quote("TEST", price, price, price))
    net = (-1 if short else 1) * (price - entry) * qty
    return (sum(order.filled_quantity for order in fills) == qty
            and all(order.side == closing for order in fills)
            and account.realized_pnl == account.cash - 2_000_000 == net
            and not account.get_position("TEST").quantity
            and not any(o.status == OrderStatus.OPEN for o in account.orders.values()))


def _cooldown(when, seed):
    # Simulate a restart during a cooldown, then an unavailable open-order page.
    ledger = SimpleNamespace(data={}, recovery_ids=frozenset(), save=lambda: None)
    hint = 6 + seed % 200
    error = RuntimeError("throttled")
    error.retry_after = hint
    PlacementCooldown(ledger).pause(error, when)
    restored = PlacementCooldown(ledger)
    attempts = []

    def verify(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise TimeoutError()

    remote = SimpleNamespace(assert_no_remote_open_orders=verify)
    due = when + timedelta(seconds=hint)
    if restored.reconcile(remote, due - timedelta(milliseconds=1)) or attempts:
        return False
    try:
        restored.reconcile(remote, due)
    except TimeoutError:
        return (restored.blocked and restored.reconcile(remote, due + timedelta(seconds=1))
                and len(attempts) == 2 and not restored.blocked)
    return False


def _health(case, when, seed):
    from .config import BotConfig, regular_session_strategy
    from .paper_health import contract_violations
    from .supervisor import pulse_issues

    broker = SimpleNamespace(sandbox_mode=True, live_mode=False)
    config = regular_session_strategy(BotConfig())
    entries = True
    if case == "contract_drift":
        alterations = (("paper_mode", False), ("max_trades_per_day", 2),
                       ("full_account_allocation", False), ("target_pct", .29),
                       ("stop_pct", .11), ("position_pct_of_account", .8),
                       ("allow_fallback", False), ("paradox_fallback", True),
                       ("trade_review_enabled", False), ("research_enabled", False),
                       ("native_stop_orders", False), ("allow_shorts", False),
                       ("paper_endpoint", True), ("daily_attempt", False))
        key, value = alterations[seed % len(alterations)]
        if key == "paper_endpoint":
            broker.live_mode = value
        elif key == "daily_attempt":
            entries = value
        else:
            config = replace(config, **{key: value})
    contract = contract_violations(config, broker, entries)
    backoff = bool(seed % 2)
    limit = 360 if backoff else 150
    age = {"bot_stale": limit + 1 + seed % 300, "future_pulse": -1 - seed % 100}.get(case, seed % limit)
    pulse = dict(at=(when - timedelta(seconds=age)).isoformat(), contract=contract, errors=0,
                 account_recovery=False, backoff=backoff, protection_urgent=case == "protection_urgent", polls=1)
    codes = {item["code"] for item in pulse_issues(pulse, when)}
    if case == "valid_pulse":
        return not contract and not codes
    return ("bot_stale" if case == "future_pulse" else case) in codes


def _retry_guard(case, seed):
    from .paper_health import apply_request

    shadow = bool(seed % 2)
    when = datetime(2026, 11, 27, 11 if shadow else 17, tzinfo=EASTERN)
    if case == "request_during_close":
        when = when.replace(hour=12, minute=59, second=seed % 60)
    research = SimpleNamespace(process=None, next_launch=100)
    observer = SimpleNamespace(process=None, next_check=100, stamp=123)
    if case == "duplicate_request":
        (observer if shadow else research).process = object()
    age = 181 + seed % 100 if case == "stale_request" else seed % 180
    request = dict(action="retry_shadow" if shadow else "retry_research",
                   at=(when - timedelta(seconds=age)).isoformat())
    if case == "unknown_request":
        request["action"] = "unsupported"
    allowed = apply_request(request, when, research, observer)
    if case == "valid_request":
        return allowed and (observer.next_check if shadow else research.next_launch) == 0
    return not allowed and research.next_launch == observer.next_check == 100 and observer.stamp == 123


def _recovery(case, when, seed):
    from .maintenance_tracking import incidents, progress
    from .repair_evidence import output_confirmed

    key = f"{seed:032x}"
    if case in ("loop_frozen", "valid_progress"):
        backoff = bool(seed % 2)
        state = {}
        pulse = dict(instance=key, polls=seed + 1, backoff=backoff)
        if progress(state, pulse, when):
            return False
        stamp = when + timedelta(seconds=(361 if backoff else 151) + seed % 90)
        pulse.update(polls=pulse["polls"] + int(case == "valid_progress"), at=stamp.isoformat())
        return progress(state, pulse, stamp) == (case == "loop_frozen")
    if case == "migrating_failure":
        rows, state = [], {}
        for i, code in enumerate(("lab_stale", "research_stale", "research_failed")):
            incidents(state, {code}, when + timedelta(seconds=60*i + seed % 30), rows.append)
        return (len({r["incident"] for r in rows}) == 1 and state["incidents"]["hourly"]["changes"] == 2
                and all(r["outcome"] in ("detected", "changed") for r in rows))
    def stamp(seconds):
        return (when - timedelta(seconds=seconds)).isoformat()

    prior = dict(id=key, action="retry_research", at=stamp(120), release="r", instance=key)
    child = dict(id=key, pid=1+seed % 8000, exit=0, accepted=stamp(116))
    pulse = dict(at=stamp(2), worker=child, instance=key, release="r")
    stamps = dict(research=stamp(85), lab=stamp(66), parallel=stamp(91))
    receipt = dict(id=key, pid=child["pid"], completed=stamp(15), stamps=stamps,
                   statuses={name: "ok" for name in stamps})
    if case == "unrelated_worker":
        receipt.update(pid=child["pid"] + 5, id=f"{seed+1:032x}")
    if case == "stale_output":
        stamps["lab"] = stamp(121 + seed % 600)
    reports = {k: dict(at=v, status="ok") for k, v in stamps.items()}
    return output_confirmed(prior, pulse, reports, receipt, when) == (case == "valid_recovery")


def passes(case: str, seed: int) -> bool:
    """True requires the expected reaction, including no warning on healthy inputs."""
    if case in TRADE_FAULTS + BRACKET_FAULTS or case in ("valid_settlement", "valid_protection"):
        return _audit(case, seed)
    if case in ("paper_target", "paper_stop", "paper_close"):
        return _settle(case, seed)
    when = datetime(2026, 11, 27, 12, 59, 1, tzinfo=EASTERN)
    if case in PULSE_FAULTS or case == "valid_pulse":
        return _health(case, when, seed)
    if case in REPAIR_FAULTS or case == "valid_request":
        return _retry_guard(case, seed)
    if case in RECOVERY_FAULTS or case in ("valid_recovery", "valid_progress"):
        return _recovery(case, when, seed)
    if case in BOOK_FAULTS or case == "fresh_quote":
        age = {"stale_quote": 31 + seed % 200, "future_quote": -1 - seed % 20}.get(case, seed % 31)
        row = dict(symbol="TEST", bid=9, ask=8 if case == "crossed_quote" else 10, last=9,
                   bid_volume=100, ask_volume=0 if case == "missing_depth" else 50,
                   synthetic=case == "synthetic_quote", asof=(when - timedelta(seconds=age)).isoformat())
        return (observed_quote(row, when) is not None) == (case == "fresh_quote")
    if case in REJECTION_FAULTS or case == "explicit_rejection":
        from .monitor import MonitorLoop
        error = (TimeoutError("HTTP 417") if case == "ambiguous_timeout" else RuntimeError("HTTP 417"))
        error.status_code = {"misleading_502": 502, "throttle": 429}.get(case, 417)
        return MonitorLoop._is_deterministic_rejection(error) == (case == "explicit_rejection")
    if case == "outage_on_retry":
        return _cooldown(when, seed)
    if case == "over_cover":
        quantity = 2 + seed % 100
        account = PaperBroker(10000)
        account.submit_order("TEST", OrderSide.SHORT, quantity, OrderType.MARKET)
        account.process_quote(Quote("TEST", *([Decimal(10)] * 3)))
        kwargs = dict(take_profit=Decimal(7), stop_loss=Decimal(11))
        account.submit_position_bracket("TEST", OrderSide.BUY, quantity - 1, **kwargs)
        try:
            account.submit_position_bracket("TEST", OrderSide.BUY, 2, **kwargs)
        except ValueError:
            return len(account.orders) == 3
        return False
    if case == "position_response_error":
        from .broker import _payload_records
        fake = SimpleNamespace(status_code=200, json=lambda: {"success": False, "data": []})
        try:
            _payload_records(fake, strict=True)
        except RuntimeError:
            return True
        return False
    raise ValueError("unknown offline recipe")
