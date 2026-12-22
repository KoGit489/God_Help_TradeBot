"""Freeze pre-window ranking estimates. Diagnostic outcomes can train, never validate, a candidate."""
from __future__ import annotations

from datetime import date, datetime
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import re

from .finalist_models import FEATURES, MIN_DAYS, MIN_SYMBOLS, SIDES, STOP, TARGET, fit

RULES = "sealed-ranking-fit-v1"
NEEDS = {3: ("target",), 5: ("positive_close",), 6: ("target", "positive_close")}
ERRORS = (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError, RecursionError)


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_canonical(value).encode()).hexdigest()


def _encode(tier, table, through, plan, methods, blocks):
    model = dict(rules=RULES, tier=tier, table=table, through=through, plan=plan, methods=methods, blocks=blocks)
    return _canonical(dict(model, checksum=_digest(model)))


def _valid_cell(cell, tier):
    if not isinstance(cell, dict) or set(cell) - {
            "target", "stop", "positive_close", "target_fraction", "close_return", "giveback", "expected_net"}:
        return False
    for name, value in cell.items():
        if type(value) not in (int, float) or not isfinite(value):
            return False
        if name in ("expected_net", "close_return"):
            if not -STOP[tier] - 1e-12 <= value <= TARGET[tier] + 1e-12:
                return False
        elif name == "target_fraction":
            if not 0 <= value <= 1:
                return False
        elif not 0 < value < 1:
            return False
    # Same observations and weighting produce each of these sets of estimates.
    return (("positive_close" in cell) == ("target_fraction" in cell)
            and ("target" in cell) == ("stop" in cell) == ("expected_net" in cell)
            and cell.get("target", 0) + cell.get("stop", 0) < 1)


def valid_model(text, tier=None, arm=None):
    """Pure and bounded. The order path never reads a journal or trains a model."""
    if arm == 7:
        from .signal_fit import valid_model as valid_signals
        return valid_signals(text, tier, arm)
    try:
        if (not isinstance(text, str) or not 0 < len(text) <= 32768
                or arm is not None and (type(arm) is not int or arm not in NEEDS)):
            return False
        model = json.loads(text)
        if (_canonical(model) != text or model.pop("checksum") != _digest(model)
                or set(model) != {"rules", "tier", "table", "through", "plan", "methods", "blocks"}
                or model["rules"] != RULES or model["tier"] not in TARGET
                or tier is not None and model["tier"] != tier
                or date.fromisoformat(model["through"]).isoformat() != model["through"]):
            return False
        blocks, table = model["blocks"], model["table"]
        if (not isinstance(blocks, list) or not blocks or len(set(blocks)) != len(blocks)
                or not all(re.fullmatch("[a-f0-9]{64}", h) for h in [model["plan"], model["methods"], *blocks])
                or set(table) != set(SIDES)):
            return False
        for series in table.values():
            if (set(series) != {"days", "symbols", "cells"} or type(series["days"]) is not int
                    or type(series["symbols"]) is not int or not MIN_DAYS <= series["days"] <= len(blocks) * MIN_DAYS
                    or not MIN_SYMBOLS <= series["symbols"] <= 3 * series["days"]
                    or set(series["cells"]) != {"0", "1"}
                    or not all(_valid_cell(cell, model["tier"]) for cell in series["cells"].values())):
                return False
        # Require evidence on both sides. Missing individual bands still abstain at decision time.
        return any(all(any(field in box for box in series["cells"].values())
                       for field in NEEDS[k] for series in table.values()) for k in ([arm] if arm else NEEDS))
    except ERRORS:
        return False


def _source(root, report, tier):
    from .finalists import POLICY, _methods
    from .locked_validation import _load

    policy = dict(POLICY, methods_digest=_methods())
    directory = root / "shadow" / "finalists" / _digest(policy)[:20]
    plan = _load(directory / "plan.json")
    forward = report["forward"][tier]
    if (report["policy"] != policy or report["promotion_eligible"] is not False
            or report["status"] == "invalid" or plan["policy"] != policy or report["plan_digest"] != _digest(plan)
            or forward["status"] != "collecting" or forward["changed_sessions"]
            or forward["promotion_eligible"] is not False):
        raise ValueError("missing, stale or revised prospective source")
    methods = _digest([policy["methods_digest"], *(Path(__file__).with_name(f"{name}.py").read_text(encoding="utf8")
                                                   for name in ("ranking_fit", "ranking_runtime"))])
    return directory / tier, plan, forward["blocks"], methods


def _directional(record):
    """Never salvage a name from a directional roster with an unobserved path."""
    if record["impaired"] or record["exchange_closed"]:
        return []
    result = []
    for side in SIDES:
        group = [r for r in record["rows"] if r["group"] == side]
        if all(r["outcome"] != "unmeasured" and r["net_return"] is not None for r in group):
            result.extend(group)
    return result


def _remap(day, rows, path, *, project=None):
    """Recover the original main nomination inputs, excluding the diagnostic 15-second book window."""
    from .backtest import _snapshot_from
    from .execution_evidence import entry_report_known, source_time
    from .forward_finalists import WAIT, _first, _known
    from .ranking_runtime import main_inputs
    from .schedule import get_trading_session
    from .shadow_replay import _roster

    session = get_trading_session(date.fromisoformat(day))
    if not path.is_file():
        raise ValueError("missing original nomination")
    roster = _roster(None, path, session, session.market_close)
    mapped = []
    for side in SIDES:
        directed = [r for r in rows if r["side"] == side]
        if not directed:
            continue
        source = _first(roster, side, True)
        if not source or len(source[:3]) != len(directed):
            raise ValueError("incomplete original nomination")
        for label, item in zip(directed, source):
            origin, raw = source_time(item["observed_at"]), item["snapshot"]
            if (item["symbol"] != label["symbol"] or source_time(item["time"]) + WAIT != source_time(label["time"])
                    or not _known(item) or not _known(raw)
                    or not entry_report_known({"asof": origin, **raw}, origin, max_age_seconds=60)):
                raise ValueError("mismatched or unverified nomination")
            snapshot = _snapshot_from(raw, when=origin)
            if project is None:
                inputs = main_inputs(snapshot, side)
                mapped.append({k: inputs[k] for k in FEATURES})
            else:
                mapped.append(project(snapshot, side))
    return mapped


def _signature(path):
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("unsafe ranking source")
    stat = path.stat()
    return [stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]


def _input_directory(directory, methods):
    # Keep paths short on Windows even when the root is a temporary replay directory.
    return directory.parents[2] / "inputs" / _digest([directory.parent.name, methods])[:20]


def _verified_source(directory, saved, source, *, publish=False):
    """Remember a rechecked copy without editing the original model inputs."""
    from .locked_validation import _load, _seal

    if saved["source"] == source:
        return True
    # A restore can change every source timestamp. Bind each receipt to both
    # the exact immutable projection and the new file signature so the next
    # bounded pass can advance past already verified dates.
    receipt = _digest([saved, source])
    path = directory / ("verified-" + receipt[:24] + ".json")
    if not publish and not path.exists():
        return False
    if (_seal(path, receipt) if publish else _load(path)) != receipt:
        raise ValueError("inconsistent source verification")
    return True


def capture(root, data, report):
    """Bind original main features at first closed audit. Never revise earlier input locks."""
    from .locked_validation import BLOCK, _load, _seal

    result = dict(status="collecting", promotion_eligible=False, blocks=[])
    try:
        directory, plan, blocks, methods = _source(root, report, "main")
        result.update(plan=_digest(plan), methods=methods)
        destination = _input_directory(directory, methods)
        budget = 2 * BLOCK
        for number, block in enumerate(blocks, 1):
            frozen = _load(directory / f"block-{number:05d}.json")
            signed = []
            for key in frozen["dates"][:block["sealed"]]:
                if date.fromisoformat(key).isoformat() != key:
                    raise ValueError("invalid day")
                record = _load(directory / (key + ".json"))
                eligible = _directional(record)
                if not eligible:
                    continue
                path = data / "shadow" / (key + ".jsonl")
                lock = destination / (key + ".json")
                source = _signature(path)
                saved = _load(lock) if lock.exists() else None
                recheck = not saved or not _verified_source(destination, saved, source)
                if recheck:
                    if not budget:
                        return dict(result, status="processing")
                    budget -= 1
                    inputs = _remap(key, eligible, path)
                    if source != _signature(path):
                        raise ValueError("recording changed during capture")
                    saved = _seal(lock, dict(day=key, record=_digest(record), inputs=inputs, source=source))
                    if inputs != saved["inputs"]:
                        return dict(result, status="source_changed")
                if saved["day"] != key or saved["record"] != _digest(record):
                    return dict(result, status="source_changed")
                if recheck:
                    _verified_source(destination, saved, source, publish=True)
                signed.append(saved)
            if block["complete"]:
                result["blocks"].append(_digest(signed))
    except ERRORS as error:
        return dict(result, status="invalid", error=type(error).__name__)
    return result


def _window(root, tier, before, *, signals=False):
    from .locked_validation import BLOCK, _load, _period
    from .schedule import EASTERN

    if tier not in TARGET or date.fromisoformat(before).isoformat() != before:
        raise ValueError("invalid training cutoff")
    path = root / "shadow" / "summary.json"
    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 32 * 1024**2:
        raise ValueError("invalid audit")
    summary = json.loads(path.read_text(encoding="utf8"))
    if summary["promotion_eligible"] is not False:
        raise ValueError("unexpected forecast source")
    directory, plan, blocks, methods = _source(root, summary["finalist_research"], tier)
    through = date.fromisoformat(plan["through"])
    created = datetime.fromisoformat(plan["created"])
    if created.utcoffset() is None or created.astimezone(EASTERN).date() != through:
        raise ValueError("inconsistent plan date")
    if tier == "main":
        projections = summary["ranking_inputs"]
        if (projections["status"] != "collecting" or projections["plan"] != _digest(plan)
                or projections["methods"] != methods or projections["promotion_eligible"] is not False):
            raise ValueError("original main inputs changed")
    periods = []
    for number, block in enumerate(blocks, 1):
        dates = _period(through)
        if dates[-1] >= before or block["complete"] is False:
            break
        lock = directory / f"block-{number:05d}.json"
        frozen = _load(lock)
        if (block["number"] != number or block["first"] != dates[0] or block["last"] != dates[-1]
                or block["sealed"] != BLOCK or block["complete"] is not True
                or frozen["plan"] != _digest(plan) or frozen["tier"] != tier or frozen["dates"] != dates):
            raise ValueError("inconsistent sealed calendar")
        inputs = projections["blocks"][number - 1] if tier == "main" else None
        periods.append((frozen, block["digest"], inputs))
        through = date.fromisoformat(dates[-1])
    if not periods:
        raise ValueError("no complete earlier periods")
    if signals:
        from .signal_fit import window
        return window(directory, _digest(plan), methods, periods, through.isoformat(),
                      summary["signal_learning"][tier])
    return directory, _digest(plan), methods, periods, through.isoformat()


def _observations(directory, tier, methods, periods):
    from .finalists import _collect
    from .locked_validation import _load

    result = []
    for frozen, expected, inputs in periods:
        records, mapped = [], []
        for day in frozen["dates"]:
            record = _load(directory / (day + ".json"))
            if (record["day"] != day or record["block"] != _digest(frozen)
                    or type(record["impaired"]) is not bool or type(record["exchange_closed"]) is not bool
                    or record["rows"] != _collect(tier, record["rows"])[day]):
                raise ValueError("invalid day in ranking fit")
            records.append(record)
            rows = _directional(record)
            if tier == "main" and rows:
                projection = _load(_input_directory(directory, methods) / (day + ".json"))
                if (projection["record"] != _digest(record) or projection["day"] != day
                        or len(rows) != len(projection["inputs"])
                        or any(set(item) != set(FEATURES) for item in projection["inputs"])):
                    raise ValueError("mismatched nomination features")
                mapped.append(projection)
                rows = _collect(tier, [{**r, **fields} for r, fields in zip(rows, projection["inputs"])])[day]
            result.extend(rows)
        if _digest([frozen, records]) != expected or tier == "main" and _digest(mapped) != inputs:
            raise ValueError("revised training data")
    return result


def _manifest(periods):
    return [_digest([records, projections]) for _, records, projections in periods]


def freeze(root, tier, before, data=None):
    """Offline only. Never consume an incomplete period or read a mutable tape to fit a candidate."""
    from .locked_validation import _seal

    try:
        directory, plan, methods, periods, through = _window(root, tier, before)
        sample = _observations(directory, tier, methods, periods)
        text = _encode(tier, fit(sample, tier), through, plan, methods, _manifest(periods))
        if valid_model(text, tier):
            # Distinguish authentic worker output from a self-consistent parameter edit.
            artifact = directory.parents[2] / "fits" / (_digest(text)[:32] + ".json")
            if _seal(artifact, text) == text:
                return text
    except ERRORS:
        pass
    return ""


def bound(root, text, tier, before, arm):
    """Check a worker artifact and its evidence prefix at adoption. No replay or refit."""
    from .locked_validation import _load

    if not valid_model(text, tier, arm):
        return False
    try:
        directory, plan, methods, periods, through = _window(root, tier, before)
        model = json.loads(text)
        return (model["through"] == through and model["plan"] == plan and model["methods"] == methods
                and model["blocks"] == _manifest(periods)
                and _load(directory.parents[2] / "fits" / (_digest(text)[:32] + ".json")) == text)
    except ERRORS:
        return False
