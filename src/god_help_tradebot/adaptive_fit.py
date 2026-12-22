"""One immutable input file per session for ranking I, with a cumulative receipt.

Only measured directional finalists from the existing prospective journal
can contribute a validation day. Auxiliary labels enter a separate, dated
stream and can affect prior estimates only. Execution dates start later.
"""
from __future__ import annotations

from datetime import date, datetime
import json
from math import isfinite
from pathlib import Path
import re
from time import monotonic

from . import ranking_fit as base, signal_fit
from .finalist_models import TARGET, SIDES
from .locked_validation import _load, _seal, _period, digest, BLOCK
from .schedule import EASTERN

RULES = "daily-prior-signals-v1"
ERRORS = base.ERRORS + (RuntimeError,)


def methods(original):
    return digest([signal_fit._methods(original), *(
        Path(__file__).with_name(k + ".py").read_text(encoding="utf8")
        for k in ("adaptive_fit", "adaptive_runtime", "adaptive_model", "market_context", "adaptive_coverage",
                  "adaptive_capture", "adaptive_history", "learning_audit"))])


def _folder(root, plan, method, tier):
    return root / "adaptive" / digest([plan, method, tier])[:20]


def _source(root, payload, tier):
    directory, plan, blocks, original = base._source(root, payload["finalist_research"], tier)
    verified = payload["signal_learning"][tier]
    if (verified["status"] != "collecting" or verified["promotion_eligible"] is not False
            or verified["plan"] != digest(plan) or verified["methods"] != signal_fit._methods(original)):
        raise ValueError("missing or changed input projection")
    boundary = date.fromisoformat(plan["through"])
    created = datetime.fromisoformat(plan["created"])
    if created.utcoffset() is None or created.astimezone(EASTERN).date() != boundary:
        raise ValueError("invalid plan")
    method = methods(original)
    return (directory, signal_fit._destination(directory, verified["methods"]), blocks,
            digest(plan), method, boundary)


def _daily(source):
    from .finalists import _collect
    directory, inputs, blocks, plan, _, boundary = source
    for n, block in enumerate(blocks, 1):
        period = _load(directory / f"block-{n:05d}.json")
        dates = _period(boundary)
        count = block["sealed"]
        if (type(count) is not int or not 0 <= count <= BLOCK or block["number"] != n
                or block["complete"] is not (count == BLOCK) or count < BLOCK and n != len(blocks)
                or period["dates"] != dates or period["plan"] != plan or period["tier"] != directory.name
                or dates[0] != block["first"] or dates[-1] != block["last"]):
            raise ValueError("discontinuous calendar")
        records = [_load(directory / (day+".json")) for day in dates[:count]]
        if digest([period, records]) != block["digest"]:
            raise ValueError("source changed")
        for day, record in zip(dates, records):
            if (record["day"] != day or record["block"] != digest(period)
                    or type(record["impaired"]) is not bool or type(record["exchange_closed"]) is not bool
                    or record["rows"] != _collect(directory.name, record["rows"])[day]):
                raise ValueError("invalid daily evidence")
            saved = _load(inputs / (day+".json")) if base._directional(record) else None
            yield day, digest([record, saved]), signal_fit._join(record, saved) if saved else [], record
        boundary = date.fromisoformat(dates[-1])


def _key(r):
    return r["day"], r["tier"], r["side"], r["symbol"]


def _aux(rows, seen, day, available):
    from .adaptive_model import FIELDS
    from .historical_inputs import valid_symbol
    from .signal_features import REGIMES
    for row in rows:
        key = _key(row)
        if key in seen or row["day"] > day or row.get("available_day", day) > day:
            continue
        if (row.get("promotion_eligible") is not False or row["tier"] not in TARGET
                or date.fromisoformat(row["day"]).isoformat() != row["day"]
                or row["side"] not in SIDES or not valid_symbol(row["symbol"])
                or row.get("regime") not in REGIMES or row["outcome"] not in ("target", "stop", "neither")
                or type(row.get("net_return")) not in (int, float) or not isfinite(row["net_return"])
                or any(type(row[k]) not in (int, float) or not 0 <= row[k] <= 1
                       for k in FIELDS if row.get(k) is not None)):
            continue
        item = {k: row.get(k) for k in ("day", "tier", "side", "symbol", "net_return", "outcome", "regime",
                                       "source", "time", "rank", *FIELDS)}
        seen.add(key)
        yield dict(item, auxiliary=True, promotion_eligible=False, available_day=max(available, day))


def _source_stamps(data, day):
    from .adaptive_coverage import _signature
    # The originals are validated by signal_fit. Bind the additional scan and
    # quote files separately to detect corrections without changing a label.
    return [list(stamp) if (stamp := _signature(data / folder / (day+".jsonl"))) else None
            for folder in (".", "learning")]


def _late(data, day, tier, folder, deadline, eligible):
    """Admit later book deliveries only at the next dated seal. No historical rewrite."""
    from .adaptive_coverage import recover, _signature
    paths = sorted((data / "supplemental").glob("????-??-??.json"), reverse=True)
    for path in [p for p in paths if p.stem < day and p.stem in eligible][:10]:
        stamp = digest([_signature(path), _signature(path.with_suffix(".jsonl")), path.stem])
        receipt = folder / ("late-" + stamp[:24] + ".json")
        if receipt.exists():
            saved = _load(receipt)
        else:
            report = recover(data, path.stem, tier, deadline=deadline)
            if report["status"] == "processing":
                raise TimeoutError
            rows = report["rows"] if report["status"] == "audited" else []
            saved = _seal(receipt, dict(stamp=stamp, rows=rows))
        if saved["stamp"] != stamp:
            raise ValueError("changed recovery")
        yield from saved["rows"]


def _project(data, day, tier, rows, sectors, deadline):
    from .market_context import restore
    from .forward_finalists import WAIT
    requests = []
    for row in rows:
        stamp = datetime.fromisoformat(row["time"])
        requests.append((row["symbol"], row["side"], tier, stamp - WAIT if tier == "main" else stamp))
    contexts = restore(data, day, requests, deadline=deadline, sectors=sectors)
    return [dict(row, **context, tier=tier, promotion_eligible=False)
            for row, context in zip(rows, contexts, strict=True)]


def _checked(saved, day, tier, label, rows):
    from .market_context import FIELDS
    if (saved["day"] != day or saved["tier"] != tier or saved["label"] != label
            or len(saved["rows"]) != len(rows)):
        raise ValueError("inconsistent daily lock")
    for a, b in zip(saved["rows"], rows):
        if (any(a[k] != v for k, v in b.items()) or a["tier"] != tier or a["promotion_eligible"] is not False
                or any(a[k] is not None and (type(a[k]) not in (int, float) or not 0 <= a[k] <= 1)
                       for k in FIELDS)):
            raise ValueError("forecast inputs changed")


def collect(root, data, payload, tier, now, history, deadline):
    """Publish new dates once, budgeted. Never replace a measured slate with supplemental names."""
    from .adaptive_coverage import recover
    from .market_context import load_sectors

    src = _source(root, payload, tier)
    plan, method = src[3:5]
    folder = _folder(root, plan, method, tier)
    manifest, days, seen = [], [], set()
    chain = digest([plan, method, tier])
    sectors, budget = load_sectors(data), 10
    today = now.astimezone(EASTERN).date().isoformat()
    for day, label, rows, record in _daily(src):
        path = folder / (day+".json")
        if day > today:
            raise ValueError("future observation")
        if path.exists():
            saved = _load(path)
            current = _source_stamps(data, day)
            if not base._verified_source(folder, saved, current):
                if not budget or monotonic() >= deadline:
                    raise TimeoutError
                budget -= 1
                if saved["rows"] != _project(data, day, tier, rows, sectors, deadline):
                    raise ValueError("original market context changed")
                if saved["status"] == "audited":
                    extra = recover(data, day, tier, deadline=deadline)
                    if extra["status"] == "processing":
                        raise TimeoutError
                    if extra["status"] != "audited" or digest(extra["rows"]) != saved["observations"]:
                        raise ValueError("changed book evidence")
                base._verified_source(folder, saved, current, publish=True)
        else:
            if not budget or monotonic() >= deadline:
                raise TimeoutError
            budget -= 1
            stamps = _source_stamps(data, day)
            primary = _project(data, day, tier, rows, sectors, deadline)
            bad = record["exchange_closed"] or record["impaired"]
            extra = (dict(status="impaired", rows=[], coverage={}, promotion_eligible=False)
                     if bad else recover(data, day, tier, deadline=deadline))
            if extra["status"] == "processing":
                raise TimeoutError
            if extra["promotion_eligible"] is not False:
                raise ValueError("invalid supplemental authority")
            observed = extra["rows"] if extra["status"] == "audited" else []
            seen.update(map(_key, primary))
            # An older archive arriving today cannot support an earlier prediction.
            auxiliary = list(_aux(observed, seen, day, today))
            if day == today:
                ready = {s["day"] for s in days if s["status"] != "impaired"}
                late = _late(data, day, tier, folder, deadline, ready)
                auxiliary.extend(_aux(late, seen, day, today))
            auxiliary.extend(_aux(history, seen, day, today))
            if stamps != _source_stamps(data, day):
                raise ValueError("unstable scan")
            saved = _seal(path, dict(day=day, tier=tier, label=label, rows=primary, auxiliary=auxiliary,
                                     source=stamps, observations=digest(observed),
                                     status=extra["status"], coverage=extra.get("coverage", {})))
        _checked(saved, day, tier, label, rows)
        seen.update(map(_key, saved["rows"] + saved["auxiliary"]))
        chain = digest([chain, saved])
        manifest.append([day, chain])
        days.append(saved)
    return dict(plan=plan, methods=method, manifest=manifest, promotion_eligible=False,
                status="collecting", through=manifest[-1][0] if manifest else None), days


def sample(days, before=None):
    selected = [s for s in days if before is None or s["day"] < before]
    if not selected:
        return [], []
    through = selected[-1]["day"]
    primary = [r for day in selected for r in day["rows"]]
    seen = set(map(_key, primary))
    auxiliary = []
    for day in selected:
        for r in day["auxiliary"]:
            if (r["promotion_eligible"] is not False or not r["day"] <= r["available_day"]
                    or r["available_day"] > through or _key(r) in seen):
                continue
            seen.add(_key(r))
            auxiliary.append(r)
    return primary, auxiliary


def _window(root, tier, before, *, read):
    if tier not in TARGET or date.fromisoformat(before).isoformat() != before:
        raise ValueError("bad cutoff")
    path = root / "shadow" / "summary.json"
    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > 32 * 1024**2:
        raise ValueError("invalid summary")
    payload = json.loads(path.read_text(encoding="utf8"))
    study = payload["adaptive_learning"]
    report = study["tiers"][tier]
    src = _source(root, payload, tier)
    plan, method = src[3:5]
    if (payload["promotion_eligible"] is not False or study["promotion_eligible"] is not False
            or report["status"] != "collecting" or report["promotion_eligible"] is not False
            or report["plan"] != plan or report["methods"] != method
            or report["watchdog"]["decision"] != "clear"):
        raise ValueError("unverified adaptive evidence")
    manifest = [(d, h) for d, h in report["manifest"] if d < before]
    if not manifest or len({d for d, _ in manifest}) != len(manifest) or manifest != sorted(manifest):
        raise ValueError("incomplete dates")
    days = []
    if read:
        folder = _folder(root, plan, method, tier)
        chain = digest([plan, method, tier])
        for day, label, rows, _ in _daily(src):
            if day >= before:
                break
            saved = _load(folder / (day+".json"))
            _checked(saved, day, tier, label, rows)
            chain = digest([chain, saved])
            if manifest[len(days)] != (day, chain):
                raise ValueError("changed evidence")
            days.append(saved)
        if len(days) != len(manifest):
            raise ValueError("missing dates")
    return plan, method, manifest, days


def _encode(tier, table, plan, method, manifest):
    through, chain = manifest[-1]
    model = dict(rules=RULES, tier=tier, table=table, plan=plan, methods=method,
                 sessions=len(manifest), through=through, chain=chain)
    return base._canonical(dict(model, checksum=digest(model)))


def valid_model(text, tier, arm=8):
    from .adaptive_model import valid
    try:
        if type(arm) is not int or arm != 8 or type(text) is not str or not 0 < len(text) <= 32768:
            return False
        m = json.loads(text)
        return (base._canonical(m) == text and m.pop("checksum") == digest(m)
                and set(m) == {"rules", "tier", "table", "through", "plan", "methods", "chain", "sessions"}
                and m["tier"] == tier and tier in TARGET and m["rules"] == RULES
                and date.fromisoformat(m["through"]).isoformat() == m["through"]
                and all(re.fullmatch("[a-f0-9]{64}", m[k]) for k in ("chain", "methods", "plan"))
                and type(m["sessions"]) is int and 20 <= m["sessions"] <= 100000
                and valid(m["table"], tier)
                and all(s["days"] <= m["sessions"] for s in m["table"]["sides"].values()))
    except ERRORS:
        return False


def extends(old, new, tier):
    if not valid_model(old, tier) or not valid_model(new, tier):
        return False
    a, b = map(json.loads, (old, new))
    return (a["plan"] == b["plan"] and a["methods"] == b["methods"] and a["sessions"] < b["sessions"]
            and a["through"] < b["through"] and a["chain"] != b["chain"] and a["table"] != b["table"])


def freeze(root, tier, before):
    """Offline worker only. The exact version must be reproducible at handoff."""
    try:
        plan, method, manifest, days = _window(root, tier, before, read=True)
        from . import adaptive_model
        primary, auxiliary = sample(days)
        table = adaptive_model.fit(primary, tier, auxiliary=auxiliary)
        if table:
            text = _encode(tier, table, plan, method, manifest)
            if valid_model(text, tier) and _seal(signal_fit._artifact(root, text), text) == text:
                return text
    except ERRORS:
        pass
    return ""


def bound(root, text, tier, before, arm, *, previous=None):
    if not valid_model(text, tier, arm):
        return False
    try:
        plan, method, manifest, _ = _window(root, tier, before, read=False)
        if previous:
            prior = json.loads(previous)
            if (not extends(previous, text, tier)
                    or manifest[prior["sessions"]-1] != (prior["through"], prior["chain"])):
                return False
        return (_encode(tier, json.loads(text)["table"], plan, method, manifest) == text
                and _load(signal_fit._artifact(root, text)) == text)
    except ERRORS:
        return False
