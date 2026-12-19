"""Rank only eligible paper replays. No price forecast is counted as a fill."""
from __future__ import annotations

from datetime import datetime
from math import isfinite

from .exits import FALLBACK_TARGET
from .schedule import EASTERN, get_trading_session


def priority(target, close):
    """Rank first by a fixed point of target support, then retention within that point."""
    # Leave a gap between bands even at maximum retention.
    return (int(max(0., min(1., target)) * 100) + .999 * max(0., min(1., close))) / 101


def miss_inputs(trade, hit):
    if hit:
        return {}
    # Count a closing gain only for a true closing-minute liquidation that
    # completed in that same session. Include stopped trades in the denominator.
    closing = False
    if trade.get("exit_trigger") == "closing_minute" and trade.get("last_exit_fill_at"):
        opened = datetime.fromisoformat(trade["opened_at"])
        done = datetime.fromisoformat(trade["last_exit_fill_at"])
        if opened.utcoffset() is not None and done.utcoffset() is not None:
            session = get_trading_session(opened.astimezone(EASTERN).date())
            closing = bool(session and session.exit_time <= done < session.market_close)
    return {"closing_minute_fill": closing, "entry_dollars": float(trade["entry_notional"])}


def valid_miss(row):
    amount = row.get("entry_dollars")
    return (type(row.get("closing_minute_fill")) is bool and type(amount) in (float, int)
            and isfinite(amount) and amount > 0
            and (not row["closing_minute_fill"] or not (row.get("stopped") or row.get("target"))
                 and row.get("exit_trigger", "closing_minute") == "closing_minute"))


def summarize_tier(rows, main):
    group = [r for r in rows if r["main"] is main]
    missed = [r for r in group if not r.get("realized_target")]
    target = .30 if main else float(FALLBACK_TARGET)
    observed = [r for r in missed if valid_miss(r)]
    retained = [r["net_pnl"] / r["entry_dollars"] for r in observed
                if r["closing_minute_fill"] and r["net_pnl"] > 0]
    progress = sum(min(1., gain / target) for gain in retained)
    n, hits = len(group), len(group) - len(missed)
    return dict(trades=n, target=target, realized_targets=hits, realized_target_rate=hits / n if n else None,
                misses=len(missed), incomplete_misses=len(missed) - len(observed),
                positive_closes=len(retained), positive_close_rate=len(retained) / len(missed) if missed else None,
                net_target_fraction=progress / len(missed) if missed else None,
                mean_net_positive_close_pct=100 * sum(retained) / len(retained) if retained else None)


def objectives(rows):
    return {"main": summarize_tier(rows, True), "fallback": summarize_tier(rows, False)}


def holds_up(before, after):
    """Require target rates to hold up. Break equal rates by net closing results."""
    if before["incomplete_misses"] or after["incomplete_misses"]:
        return False
    if not before["trades"] or not after["trades"]:
        return True  # pooled validation enforces both samples
    def key(r):
        return (r["realized_target_rate"], r["positive_close_rate"] or 0, r["net_target_fraction"] or 0)
    return key(after) >= key(before)


def training_key(result):
    """Use the two target rates before any credit for profitable misses or dollar P&L."""
    groups = objectives(result["logger_evidence"]["rows"])
    rates = tuple(v["realized_target_rate"] if v["trades"] else -1 for v in groups.values())
    missed = sum(v["misses"] for v in groups.values())
    closings = sum(v["positive_closes"] for v in groups.values())
    progress = sum((v["net_target_fraction"] or 0) * v["misses"] for v in groups.values())
    return (*rates, closings / missed if missed else 1, progress / missed if missed else 1, result["net_pnl"])
