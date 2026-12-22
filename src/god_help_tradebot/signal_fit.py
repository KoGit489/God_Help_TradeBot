"""Decision-time signal projections and immutable, pre-window H challengers.

The existing finalist journal supplies the forward labels and roster. Its
comparison methods and sealed predictions are never rewritten. Recover only
the same nominated names, never a later replacement or a post-entry scan.
"""
from __future__ import annotations

from datetime import date
import json
from math import isfinite
from pathlib import Path
import re
from time import monotonic

from . import ranking_fit as base, signal_features, signal_model
from .finalist_models import FEATURES, TARGET
from .locked_validation import BLOCK, _load, _seal

RULES = "sealed-signal-fit-v1"


def _methods(original):
    return base._digest([original, *(Path(__file__).with_name(name + ".py").read_text(encoding="utf8")
                                     for name in ("signal_features", "signal_model", "signal_fit",
                                                  "selection_signals", "fallback"))])


def _destination(directory, methods):
    return directory.parents[2] / "signal-inputs" / base._digest([directory.parent.name, directory.name, methods])[:20]


def _fallback(day, rows, path, deadline):
    from .execution_evidence import entry_report_known, fresh, source_time
    from .fallback import shadow_slots
    from .fallback_features import features
    from .fallback_study import _observations
    from .forward_finalists import _known
    from .schedule import get_trading_session

    session = get_trading_session(date.fromisoformat(day))
    slots, seen = {}, {}
    last = session.market_open
    for when, raw in _observations(path, session, deadline):
        if not raw.get("picks"):
            continue
        observed = source_time(raw.get("observed_at", when))
        if (when < last or not fresh(observed, when, 60) or not _known(raw)
                or not entry_report_known({"asof": when, **raw}, when, max_age_seconds=60)
                or type(raw.get("post_entry", False)) is not bool):
            raise ValueError("invalid fallback scan")
        last = when
        for pick in shadow_slots(raw["picks"], when, session, seen):
            rank = pick.get("ranks", {}).get("competition_" + pick["side"])
            if rank and not raw.get("post_entry", False):
                key = pick["side"], rank
                if key in slots:
                    raise ValueError("ambiguous nomination")
                slots[key] = when, observed, pick
        if all((r["side"], r["rank"]) in slots for r in rows):
            break

    result = []
    for row in rows:
        when, observed, pick = slots[row["side"], row["rank"]]
        if (pick["symbol"] != row["symbol"] or when != source_time(row["time"])
                or any(not _known(item) or not entry_report_known({"asof": observed, **item}, observed,
                                                                  max_age_seconds=60)
                       for item in (pick, pick["evidence"]))):
            raise ValueError("changed fallback nominee")
        # The original study measured time remaining at sidecar receipt.
        # Reconcile that record, then use the earlier live ranking clock.
        receipt = features(pick["side"], pick["evidence"], when, session, price=pick.get("signal_price"),
                           low=pick.get("signal_low"), high=pick.get("signal_high"),
                           volume=pick.get("signal_volume"), spread_pct=pick.get("scan_spread_pct"))
        if any(receipt[k] != row[k] for k in FEATURES):
            raise ValueError("changed fallback inputs")
        result.append(signal_features.fallback_raw(pick, observed))
    return result


def _join(record, saved):
    rows = base._directional(record)
    if (saved["day"] != record["day"] or saved["record"] != base._digest(record)
            or len(rows) != len(saved["inputs"])):
        raise ValueError("mismatched signal evidence")
    result = []
    for row, fields in zip(rows, saved["inputs"]):
        if (set(fields) != {*signal_features.FIELDS, "regime"}
                or fields["regime"] not in signal_features.REGIMES
                or any(x is not None and (type(x) not in (float, int) or not isfinite(x) or not 0 <= x <= 1)
                       for x in (fields[k] for k in signal_features.FIELDS))):
            raise ValueError("invalid signal projection")
        result.append({**row, **fields})
    return result


def _capture(root, data, report, tier, deadline):
    from .finalists import _collect

    result = dict(status="collecting", promotion_eligible=False, blocks=[],
                  coverage=dict(sealed_sessions=0, impaired=0, closed=0,
                                **{side: dict(no_roster=0, incomplete=0, measured=0) for side in base.SIDES}))
    directory, plan, blocks, original = base._source(root, report, tier)
    methods = _methods(original)
    result.update(plan=base._digest(plan), methods=methods)
    destination = _destination(directory, methods)
    budget, sample = 2 * BLOCK, []
    for number, block in enumerate(blocks, 1):
        frozen = _load(directory / f"block-{number:05d}.json")
        signed, records = [], []
        if frozen["plan"] != result["plan"] or frozen["tier"] != tier:
            raise ValueError("inconsistent plan")
        for day in frozen["dates"][:block["sealed"]]:
            if date.fromisoformat(day).isoformat() != day:
                raise ValueError("invalid date")
            record = _load(directory / (day + ".json"))
            if (record["day"] != day or record["block"] != base._digest(frozen)
                    or record["rows"] != _collect(tier, record["rows"])[day]):
                raise ValueError("inconsistent roster")
            records.append(record)
            rows = base._directional(record)
            coverage = result["coverage"]
            coverage["sealed_sessions"] += 1
            if record["impaired"] or record["exchange_closed"]:
                coverage["impaired" if record["impaired"] else "closed"] += 1
            else:
                for side in base.SIDES:
                    present = any(r["group"] == side for r in record["rows"])
                    measured = any(r["side"] == side for r in rows)
                    coverage[side]["measured" if measured else "incomplete" if present else "no_roster"] += 1
            if not rows:
                continue
            path = data / ("shadow" if tier == "main" else "fallback") / (day + ".jsonl")
            source = base._signature(path)
            lock = destination / (day + ".json")
            saved = _load(lock) if lock.exists() else None
            if not saved or not base._verified_source(destination, saved, source):
                if not budget or monotonic() >= deadline:
                    return dict(result, status="processing")
                budget -= 1
                fields = (base._remap(day, rows, path, project=signal_features.main) if tier == "main"
                          else _fallback(day, rows, path, deadline))
                if base._signature(path) != source:
                    raise ValueError("unstable source")
                saved = _seal(lock, dict(day=day, record=base._digest(record), inputs=fields, source=source))
                if saved["inputs"] != fields:
                    return dict(result, status="source_changed")
                base._verified_source(destination, saved, source, publish=True)
            sample.extend(_join(record, saved))
            signed.append(saved)
        if block["digest"] != base._digest([frozen, records]):
            raise ValueError("changed labels")
        if block["complete"]:
            result["blocks"].append(base._digest(signed))

    result["diagnostics"] = signal_model.diagnostics(sample, tier)
    result["latest"] = [r for r in sample[-6:] if r["day"] == sample[-1]["day"]]
    return result


def capture(root, data, report, *, deadline=float("inf")):
    """Refresh diagnostics on every newly measured day, independent of fitting."""
    results = {}
    for tier in TARGET:
        try:
            results[tier] = _capture(root, data, report, tier, deadline)
        except TimeoutError:
            results[tier] = dict(status="processing", promotion_eligible=False)
        except base.ERRORS as error:
            results[tier] = dict(status="invalid", promotion_eligible=False, error=type(error).__name__)
    return results


def window(directory, plan, methods, periods, through, summary):
    """Bind exactly the same earlier calendar and labels as the A-G tests."""
    identity = _methods(methods)
    if (summary["status"] != "collecting" or summary["plan"] != plan
            or summary["methods"] != identity or summary["promotion_eligible"] is not False):
        raise ValueError("unverified projection")
    inputs = summary["blocks"][:len(periods)]
    if len(inputs) != len(periods):
        raise ValueError("incomplete projection")
    manifest = [base._digest(pair) for pair in zip(base._manifest(periods), inputs)]
    return directory, plan, methods, periods, through, identity, inputs, manifest


def _encode(tier, table, through, plan, methods, blocks):
    model = dict(rules=RULES, tier=tier, table=table, through=through, plan=plan, methods=methods, blocks=blocks)
    return base._canonical(dict(model, checksum=base._digest(model)))


def valid_model(text, tier, arm=7):
    try:
        if type(arm) is not int or arm != 7 or type(text) is not str or not 0 < len(text) <= 32768:
            return False
        model = json.loads(text)
        if (base._canonical(model) != text or model.pop("checksum") != base._digest(model)
                or set(model) != {"rules", "tier", "table", "through", "plan", "methods", "blocks"}
                or model["rules"] != RULES or model["tier"] != tier or tier not in TARGET
                or date.fromisoformat(model["through"]).isoformat() != model["through"]):
            return False
        blocks = model["blocks"]
        return (type(blocks) is list and len(blocks) >= 2 and len(blocks) == len(set(blocks))
                and all(re.fullmatch("[a-f0-9]{64}", h) for h in [model["plan"], model["methods"], *blocks])
                and signal_model.valid(model["table"], tier)
                and all(side["days"] <= BLOCK * len(blocks) for side in model["table"]["sides"].values()))
    except base.ERRORS:
        return False


def extends(old, new, tier):
    if not valid_model(old, tier) or not valid_model(new, tier):
        return False
    a, b = json.loads(old), json.loads(new)
    return (a["through"] < b["through"] and a["plan"] == b["plan"] and a["methods"] == b["methods"]
            and len(a["blocks"]) < len(b["blocks"]) and b["blocks"][:len(a["blocks"])] == a["blocks"]
            and a["table"] != b["table"])


def _artifact(root, text):
    return root / "fits" / (base._digest(text)[:32] + ".json")


def freeze(root, tier, before):
    """No partial blocks, post-entry controls, synthetic fills or held-out dates."""
    try:
        directory, plan, methods, periods, through, identity, inputs, manifest = base._window(
            root, tier, before, signals=True)
        # Verify the original labels, dates and primary projection receipts.
        original = base._observations(directory, tier, methods, periods)
        sample = []
        for (frozen, expected, _), digest in zip(periods, inputs):
            signed, records = [], []
            for day in frozen["dates"]:
                record = _load(directory / (day + ".json"))
                records.append(record)
                if base._directional(record):
                    saved = _load(_destination(directory, identity) / (day + ".json"))
                    sample.extend(_join(record, saved))
                    signed.append(saved)
            if base._digest(signed) != digest or base._digest([frozen, records]) != expected:
                return ""
        if len(original) != len(sample) or (tier == "main" and any(
                any(r[k] != s[k] for k in FEATURES) for r, s in zip(original, sample))):
            return ""
        table = signal_model.fit(sample, tier)
        if table:
            text = _encode(tier, table, through, plan, identity, manifest)
            if valid_model(text, tier) and _seal(_artifact(root, text), text) == text:
                return text
    except base.ERRORS:
        pass
    return ""


def bound(root, text, tier, before, arm):
    if not valid_model(text, tier, arm):
        return False
    try:
        _, plan, _, _, through, identity, _, manifest = base._window(root, tier, before, signals=True)
        model = json.loads(text)
        return (model["through"] == through and model["plan"] == plan and model["methods"] == identity
                and model["blocks"] == manifest and _load(_artifact(root, text)) == text)
    except base.ERRORS:
        return False
