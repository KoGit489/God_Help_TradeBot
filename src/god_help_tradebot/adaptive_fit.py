"""One immutable input file per session for ranking I, with a cumulative receipt.

Only measured directional finalists from the existing prospective journal
can contribute a validation day. Auxiliary labels enter a separate, dated
stream and can affect prior estimates only. Execution dates start later.
"""
from __future__ import annotations

from collections import Counter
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
                  "adaptive_capture", "adaptive_history", "learning_audit", "research_quality",
                  "capture_audit", "main_research", "fallback_history", "opening_archive",
                  "candidate_quality", "selection_review", "cohort_audit",
                  "history_recovery", "history_partitions", "strategy_lab"))])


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


def _aux(rows, seen, day, available, counts=None, *, limit=None):
    from .adaptive_model import FIELDS
    from .historical_inputs import valid_symbol
    from .signal_features import REGIMES
    counts = counts if counts is not None else Counter()
    n = 0
    for row in rows:
        key = _key(row)
        family = f'{row["tier"]}/{row["side"]}/{row.get("source")}'
        counts["received/"+family] += 1
        if key in seen or row["day"] > day or row.get("available_day", day) > day:
            counts[("duplicate/" if key in seen else "unavailable/")+family] += 1
            continue
        if (row.get("promotion_eligible") is not False or row["tier"] not in TARGET
                or date.fromisoformat(row["day"]).isoformat() != row["day"]
                or row["side"] not in SIDES or not valid_symbol(row["symbol"])
                or row.get("regime") not in REGIMES or row["outcome"] not in ("target", "stop", "neither")
                or type(row.get("net_return")) not in (int, float) or not isfinite(row["net_return"])
                or not any(row.get(k) is not None for k in FIELDS)
                or any(row.get(k) for k in ("synthetic","inferred","delayed","post_entry"))
                or any(type(row[k]) not in (int, float) or not 0 <= row[k] <= 1
                       for k in FIELDS if row.get(k) is not None)):
            counts["invalid/"+family] += 1
            continue
        if limit is not None and n >= limit:
            counts["deferred/"+family] += 1
            continue
        item = {k: row.get(k) for k in ("day", "tier", "side", "symbol", "net_return", "outcome", "regime",
                                       "source", "time", "rank", *FIELDS)}
        seen.add(key)
        counts["retained/"+family] += 1
        n += 1
        yield dict(item, auxiliary=True, promotion_eligible=False, available_day=max(available, day))


def _source_stamps(data, day):
    from .adaptive_coverage import _signature
    # The originals are validated by signal_fit. Bind the additional scan and
    # quote files separately to detect corrections without changing a label.
    return [list(stamp) if (stamp := _signature(data / folder / (day+".jsonl"))) else None
            for folder in (".", "learning", "shadow/health", "learning/health")]


def _late(data, day, tier, folder, deadline, eligible, stats):
    """Check unseen deliveries oldest first, including after today's seal."""
    from .adaptive_coverage import recover, _signature
    paths = sorted((data / "supplemental").glob("????-??-??.json"))
    for path in paths:
        if path.stem not in eligible or path.stem > day:
            continue
        def signature():
            return digest([_signature(path), _signature(path.with_suffix(".jsonl")), path.stem,
                           _source_stamps(data, path.stem)])
        stamp = signature()
        receipt = folder / ("late-" + stamp[:24] + ".json")
        if receipt.exists():
            saved = _load(receipt)
        else:
            if stats["checked"] >= 10 or monotonic() >= deadline:
                stats["pending"] += 1
                continue
            stats["checked"] += 1
            if _signature(path)[0] <= 4096:
                try:
                    if date.fromisoformat(json.loads(path.read_bytes())["available_day"]).isoformat() > day:
                        stats["future"] += 1
                        stats["checked"] -= 1
                        continue
                except (ValueError, KeyError, TypeError):
                    pass
            report = recover(data, path.stem, tier, deadline=deadline)
            if report["status"] in ("pending","processing") or stamp != signature():
                stats["pending"] += 1
                continue
            rows = report["rows"] if report["status"] == "audited" else []
            saved = _seal(receipt, dict(stamp=stamp, received=day, status=report["status"], rows=rows))
        if saved["stamp"] != stamp or saved["received"] > day:
            raise ValueError("changed recovery")
        stats[saved["status"]] += 1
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


def _identities(root, day, rows):
    """Only use dated identifiers for concentration checks, never as predictors."""
    directory = root / "webull"
    if not (directory / "history-recovery-v1.sqlite3").is_file():
        return
    from .history_recovery import Archive
    archive = Archive(directory, day)
    for r in rows:
        info = archive.metadata(r["symbol"]) if archive.safe(r["symbol"]) else {}
        for k in ("issuer_id","event_id"):
            v = info.get(k)
            if type(v) is str and 0 < len(v) <= 128:
                r[k] = v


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
    from .research_quality import joint, version

    src = _source(root, payload, tier)
    plan, method = src[3:5]
    folder = _folder(root, plan, method, tier)
    protocol = version(root, tier, plan, method, publish=True)
    late_counts = Counter()
    checked_late = False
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
                original = [{k:v for k,v in r.items() if k not in ("issuer_id","event_id")} for r in saved["rows"]]
                if original != _project(data, day, tier, rows, sectors, deadline):
                    raise ValueError("original market context changed")
                if saved["status"] == "audited":
                    extra = recover(data, day, tier, deadline=deadline, include_supplemental=False)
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
            if primary:
                _identities(root, day, primary)
            bad = record["exchange_closed"]
            extra = (dict(status="impaired", rows=[], coverage={}, promotion_eligible=False)
                     if bad else recover(data, day, tier, deadline=deadline, include_supplemental=False))
            if extra["status"] == "processing":
                raise TimeoutError
            if extra["promotion_eligible"] is not False:
                raise ValueError("invalid supplemental authority")
            observed = extra["rows"] if extra["status"] == "audited" else []
            seen.update(map(_key, primary))
            # An older archive arriving today cannot support an earlier prediction.
            utilization = Counter()
            auxiliary = list(_aux(observed, seen, day, today, utilization))
            if not checked_late:
                ready = {s["day"] for s in days} | {day}
                late = _late(data, today, tier, folder, deadline, ready, late_counts)
                auxiliary.extend(_aux(late, seen, today, today, utilization, limit=3000))
                checked_late = True
            # Bounded archive writes per seal. The remainder stays in the
            # historical source for subsequent seals, in chronological order.
            auxiliary.extend(_aux(history, seen, day, today, utilization, limit=6000))
            if stamps != _source_stamps(data, day):
                raise ValueError("unstable scan")
            comparison = folder / ("compare-"+day+".json")
            saved = _seal(path, dict(day=day, tier=tier, label=label, rows=primary, auxiliary=auxiliary,
                                     comparison=digest(_load(comparison)) if comparison.exists() else None,
                                     protocol=protocol["chain"], joint=joint(record, primary), utilization=utilization,
                                     source=stamps, observations=digest(observed),
                                     status=extra["status"], coverage=extra.get("coverage", {})))
        _checked(saved, day, tier, label, rows)
        if saved["protocol"] != protocol["chain"]:
            raise ValueError("protocol changed")
        seen.update(map(_key, saved["rows"] + saved["auxiliary"]))
        chain = digest([chain, saved])
        manifest.append([day, chain])
        days.append(saved)
    if not checked_late:
        waiting = _late(data, today, tier, folder, deadline, {d["day"] for d in days}, late_counts)
        late_counts["awaiting_next_seal"] = len({_key(r) for r in waiting} - seen)
    return dict(plan=plan, methods=method, manifest=manifest, promotion_eligible=False,
                protocol=protocol, deliveries=late_counts,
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
            or not read and report["watchdog"]["decision"] != "clear"):
        raise ValueError("unverified adaptive evidence")
    from .research_quality import version
    protocol = version(root, tier, plan, method)
    if protocol != report["protocol"]:
        raise ValueError("research version mismatch")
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
            if saved["protocol"] != protocol["chain"]:
                raise ValueError("unverified protocol")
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
        from .learning_audit import evaluate
        from .research_quality import version
        _, table, _, guard = evaluate(_folder(root, plan, method, tier), tier, days,
                                      version(root, tier, plan, method))
        if table and guard["decision"] == "clear":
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
