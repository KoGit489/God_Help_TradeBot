"""Offline, precommitted studies of finalist selection. No trading or promotion interface."""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path

from .finalist_comparison import FAMILY, GROUPS, POST, compare, predict
from .finalist_models import (ARMS, FEATURES, MAX_WEIGHT, MIN_BAND, MIN_DAYS, MIN_SYMBOLS, PRIOR_DAYS,
                              SIDES, TARGET, STOP, fit)
from .historical_inputs import valid_symbol
from .locked_validation import BLOCK, _load, _period, _seal, digest
from .schedule import EASTERN, get_trading_session

RULES = "frozen-finalists-v1"
POLICY = dict(rules=RULES, arms=ARMS, target=TARGET, stop=STOP, forecasts="earlier_blocks_only",
              days=BLOCK, min_dates=MIN_DAYS, min_symbols=MIN_SYMBOLS, max_ticker_weight=MAX_WEIGHT,
              band_cut=.5, event_pseudocount=1, min_band_dates=MIN_BAND, shrinkage_days=PRIOR_DAYS, comparisons=FAMILY,
              groups={k: list(v) for k, v in GROUPS.items()}, review="two_consecutive_complete_blocks",
              promotion_eligible=False)


def _methods():
    # Bind each prospective series to the feature, replay, ranking and evaluation
    # definitions. Even an unversioned edit must start a fresh series. Normalize
    # line endings so a Windows checkout and a VPS install agree.
    files = ("finalist_models", "finalist_comparison", "finalists", "forward_finalists", "shadow_replay",
             "shadow_sim", "shadow_capture", "fallback_features", "fallback_comparison", "fallback_study")
    return digest({name: Path(__file__).with_name(name + ".py").read_text(encoding="utf8") for name in files})


def _number(value):
    return type(value) in (int, float) and isfinite(value)


def _collect(tier, rows, bars=False):
    by_day = defaultdict(list)
    groups = GROUPS[tier] + (POST if tier == "fallback" and not bars else ())
    for row in rows:
        day, side, group = row["day"], row["side"], row["group"]
        direction = group.removeprefix("post_")
        stamp = datetime.fromisoformat(row["time"].replace("Z", "+00:00"))
        session = get_trading_session(date.fromisoformat(day))
        label, net, gave = row["outcome"], row.get("net_return"), row.get("gave_back")
        if (not session or stamp.utcoffset() is None
                or stamp.astimezone(EASTERN).date().isoformat() != day or stamp >= session.exit_time
                or tier == "fallback" and stamp < session.market_open + timedelta(minutes=15)
                or group not in groups or side not in SIDES or direction in SIDES and side != direction
                or group == "bearish" and side != "short" or not valid_symbol(row["symbol"])
                or type(row["rank"]) is not int or row["rank"] not in (1, 2, 3)
                or label not in ("target", "stop", "neither", "unmeasured")
                or net is not None and (not _number(net) or label == "unmeasured" or bars and label != "neither")
                or gave is not None and (type(gave) is not bool or bars or net is None or gave != (net <= 0))
                or any(v is not None and (not _number(v) or not 0 <= v <= 1)
                       for v in (row.get(k) for k in FEATURES))):
            raise ValueError("invalid finalist observation")
        by_day[day].append({k: row.get(k) for k in (
            "day", "time", "group", "rank", "symbol", "side", *FEATURES, "outcome", "net_return", "gave_back")})
    for slate in by_day.values():
        slate.sort(key=lambda r: (r["group"], r["rank"]))
        for group in groups:
            picks = [r for r in slate if r["group"] == group]
            if (len({r["symbol"] for r in picks}) != len(picks) or len({r["time"] for r in picks}) > 1
                    or [r["rank"] for r in picks] != list(range(1, len(picks)+1))):
                raise ValueError("duplicate ticker, skipped rank or mixed decision time")
    return by_day


def _history(tier, rows, now, session_days=None):
    daily = _collect(tier, rows, bars=True)
    schedule = set(daily if session_days is None else session_days)
    if set(daily) - schedule:
        raise ValueError("roster outside historical evaluation dates")
    dates = sorted(day for day in schedule if
                   get_trading_session(date.fromisoformat(day)).market_close + timedelta(minutes=20) <= now)
    # Match the twenty-session warmup used by both locked historical comparisons,
    # including dates on which the observed universe supplied no ranked candidate.
    prior = [r for day in dates[:BLOCK] for r in daily[day]]
    records = []
    for start in range(BLOCK, len(dates), BLOCK):
        model = fit(prior, tier, bars=True)
        for day in dates[start:start+BLOCK]:
            slate = daily[day]
            records.append(dict(rows=slate, predictions=predict(slate, model)))
            prior.extend(slate)
    return dict(status="exploratory" if records else "waiting_for_history", days=len(records),
                sessions=len(dates), warmup=min(BLOCK, len(dates)),
                groups={k: compare(records, tier, k) for k in GROUPS[tier]}, promotion_eligible=False)


def _forward(folder, plan, tier, rows, now, bad):
    """A frozen model and calendar precede each test block. A sealed day includes even absent paths."""
    daily = _collect(tier, rows)
    today = now.astimezone(EASTERN).date()
    through = date.fromisoformat(plan["through"])
    directory = folder / tier
    blocks, drift, prior, previous = [], [], [], set()
    while True:
        number = len(blocks) + 1
        lock = directory / f"block-{number:05d}.json"
        model = fit(prior, tier)
        frozen = (_load(lock) if lock.exists() else _seal(lock, dict(
            plan=digest(plan), tier=tier, dates=_period(through), model=model)))
        dates = frozen["dates"]
        if (frozen["plan"] != digest(plan) or frozen["tier"] != tier or frozen["model"] != model
                or len(dates) != BLOCK or dates != sorted(set(dates)) or date.fromisoformat(dates[0]) <= through):
            raise ValueError("inconsistent finalist block")
        records = []
        for key in dates:
            day = date.fromisoformat(key)
            session = get_trading_session(day)
            if day > today or (session and now < session.market_close + timedelta(minutes=20)):
                break
            slate = daily.get(key, []) if session and key not in bad else []
            current = dict(day=key, block=digest(frozen), impaired=key in bad, exchange_closed=session is None,
                           rows=slate, predictions=predict(slate, model))
            sealed = _seal(directory / (key + ".json"), current)
            if sealed["day"] != key or sealed["block"] != current["block"]:
                raise ValueError("misplaced finalist evidence")
            if (today-day).days <= 365 and sealed != current:
                drift.append(key)
            records.append(sealed)
        complete = len(records) == BLOCK
        block = dict(number=number, first=dates[0], last=dates[-1], sealed=len(records), complete=complete,
                     observations=sum(bool(r["rows"]) for r in records), impaired=sum(r["impaired"] for r in records),
                     digest=digest([frozen, records]), earlier_evidence=model)
        blocks.append(block)
        if not complete:
            break
        results = {k: compare(records, tier, k, period=number) for k in GROUPS[tier]}
        if tier == "fallback":
            block["after_entry_only"] = {k: compare(records, tier, k) for k in POST}
        passed = {group + "/" + arm for group, report in results.items()
                  for arm, stats in report["arms"].items() if stats["review_pass"]}
        block["groups"] = results
        block["repeated_for_review"] = sorted(previous & passed) if not drift else []
        previous = passed
        prior.extend(r for rec in records for r in rec["rows"])
        through = date.fromisoformat(dates[-1])
    return dict(status="source_changed" if drift else "collecting", changed_sessions=drift,
                blocks=blocks, promotion_eligible=False)


def audit(root, now, historical, observed, impaired, pending=(), schedules=None):
    """Keep archived bars, prospective decisions, and after-entry controls separate."""
    report = dict(status="collecting", promotion_eligible=False, policy=POLICY, historical={}, forward={},
                  method="A is original roster order, a proxy on M5. No pick is replaced for a missing path. "
                         "B/C/E use decision-time features. D estimates target before stop. F estimates a positive "
                         "closing exit among all misses including stops. G compares target, survival, positive close, "
                         "retained fraction, net return, lower giveback and feature strength, in that order. Ties keep "
                         "original order. Coarse bands use mean remaining, safety and persistence or mean retention "
                         "and safety for closing forecasts. Thin matched volume discounts remaining movement by "
                         "the square root of the same-clock ratio, capped at one. Earlier directional dates receive "
                         "equal weight. Returns "
                         "in training are clipped to bracket bounds. Giveback requires a prior executable gain. "
                         "M5 marks are gross proxies only. Forward outcomes use sampled single-share paths with costs. "
                         "Paired rates need all three paths. Exact sign tails adjust for all arms, groups and repeated "
                         "windows. Two consecutive complete diverse blocks with no loss of participation, higher "
                         "mean net, no more stops or worse drawdown permit review only. No orders or promotion.")
    try:
        policy = dict(POLICY, methods_digest=_methods())
        report["policy"] = policy
        folder = root / "shadow" / "finalists" / digest(policy)[:20]
        today = now.astimezone(EASTERN).date()
        plan = _seal(folder / "plan.json", dict(created=now.isoformat(), through=today.isoformat(), policy=policy))
        if plan["policy"] != policy or date.fromisoformat(plan["through"]) > today:
            raise ValueError("inconsistent finalist plan")
        report.update(plan_digest=digest(plan), locked_at=plan["created"])
        for tier in GROUPS:
            report["historical"][tier] = _history(tier, historical.get(tier, []), now, (schedules or {}).get(tier))
            if tier in pending:
                result = dict(status="waiting_for_inputs", promotion_eligible=False)
            else:
                result = _forward(folder, plan, tier, observed.get(tier, []), now, impaired.get(tier, ()))
            report["forward"][tier] = result
            if result["status"] != "collecting" and report["status"] != "source_changed":
                report["status"] = result["status"]
    except (ValueError, OSError, AttributeError, TypeError, KeyError, OverflowError) as exc:
        report.update(status="invalid", error=type(exc).__name__)
    return report
