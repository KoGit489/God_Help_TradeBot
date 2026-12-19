"""Permanent prospective comparison plans. Exploratory history cannot replace a sealed observation."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, timedelta
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .historical_inputs import valid_symbol
from .opening_comparison import MODELS
from .schedule import EASTERN, get_trading_session

RULES = "fixed-calendar-validation-v1"
BASE, TRIAL = "competition", "expanded"
BLOCK = 20


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _load(path):
    if path.is_symlink() or path.stat().st_size > 32 * 1024**2:
        raise ValueError("invalid validation file")
    record = json.loads(path.read_text(encoding="utf8"))
    if record["checksum"] != digest(record["content"]):
        raise ValueError("validation checksum mismatch")
    return record["content"]


def _seal(path, content):
    """Publish a complete file only if no writer has published that name. Never overwrite an older record."""
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise ValueError("invalid validation directory")
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile("w", dir=path.parent, encoding="utf8", delete=False) as out:
            tmp = Path(out.name)
            try:
                json.dump(dict(checksum=digest(content), content=content), out, allow_nan=False)
                out.flush()
                os.fsync(out.fileno())
            except Exception:
                out.close()
                tmp.unlink(missing_ok=True)
                raise
        try:
            # Windows rename fails if the target exists. POSIX rename would
            # overwrite it, so publish by exclusive hard link there.
            if os.name == "nt":
                os.rename(tmp, path)
            else:
                os.link(tmp, path)
        except FileExistsError:
            pass
        finally:
            tmp.unlink(missing_ok=True)
    return _load(path)


def _period(after):
    days = []
    while len(days) < BLOCK:
        after += timedelta(days=1)
        if get_trading_session(after):
            days.append(after.isoformat())
    return days


def _collect(comparison):
    daily = {key: [] for key in comparison["session_days"]}
    seen, names = set(), set()
    for row in comparison["forward_rows"]:
        day, model, slot = row["day"], row["model"], row["rank"]
        if (day not in daily or model not in MODELS or type(slot) is not int or slot not in (1, 2, 3)
                or not valid_symbol(row["symbol"]) or row["side"] not in ("long", "short")
                or row["outcome"] not in ("target", "stop", "neither", "unmeasured")
                or type(row["ambiguous_stop"]) is not bool or row["ambiguous_stop"] and row["outcome"] != "stop"
                or (day, model, slot) in seen or (day, model, row["symbol"]) in names):
            raise ValueError("conflicting candidate data")
        seen.add((day, model, slot))
        names.add((day, model, row["symbol"]))
        daily[day].append(row)
    if any(rank > 1 and (d, m, rank-1) not in seen for d, m, rank in seen):
        raise ValueError("incomplete ranking")
    for group in daily.values():
        group.sort(key=lambda row: (row["model"], row["rank"]))
    return daily


def _paired(records):
    counts = Counter()
    for day in records:
        selected = {r["model"]: r for r in day["ranking"] if r["rank"] == 1}
        if any(k not in selected or selected[k]["outcome"] == "unmeasured" for k in (BASE, TRIAL)):
            continue
        counts["paired"] += 1
        left, right = (selected[k]["outcome"] == "target" for k in (BASE, TRIAL))
        counts["baseline_targets"] += left
        counts["challenger_targets"] += right
        counts["gained"] += right and not left
        counts["lost"] += left and not right
    return {k: counts[k] for k in ("paired", "baseline_targets", "challenger_targets", "gained", "lost")}


def _audit(root, comparison, now, recorded, impaired_days, tier):
    today = now.astimezone(EASTERN).date()
    daily = _collect(comparison)
    policy = dict(rules=RULES, model_rules=comparison["rules"], models=list(MODELS), sessions=BLOCK,
                  comparator=BASE, challenger=TRIAL, rank=1, endpoint="target_before_stop", promotion_eligible=False)
    if tier == "fallback":
        policy.update(tier=tier, models=[BASE, TRIAL], comparator_rule="same_roster_volume",
                      challenger_rule="first_fixed_clock_fallback", endpoint="4_before_minus_2")
    elif tier != "main":
        raise ValueError("unknown tier")
    folder = root / "shadow" / "locked" / digest(policy)[:20]
    history = {d: rows for d, rows in daily.items() if date.fromisoformat(d) <= today}
    plan = _seal(folder / "plan.json", dict(policy=policy, created=now.isoformat(), through=today.isoformat(),
                                           initial_history=history))
    if plan["policy"] != policy or date.fromisoformat(plan["through"]) > today:
        raise ValueError("inconsistent validation epoch")
    through = date.fromisoformat(plan["through"])
    live = defaultdict(list)
    for row in recorded:
        if tier == "fallback":
            if (row["side"] not in ("long", "short") or not valid_symbol(row["symbol"])
                    or row["day"] != row["time"][:10] or row["rank"] not in (1, 2, 3)
                    or row["outcome"] not in ("target", "stop", "neither", "unmeasured")):
                raise ValueError("invalid forward fallback observation")
            live[row["day"]].append({k: row.get(k) for k in (
                "symbol", "time", "side", "model", "rank", "outcome", "post_entry", "exit",
                "net_return", "positive_close")})
        elif row.get("cohort") == "forward" and row.get("promotion_eligible") is False:
            live[row["time"][:10]].append({k: row.get(k) for k in (
                "symbol", "time", "side", "main", "profile", "rank", "watched", "status", "path_gap",
                "borrow", "exit", "entry_time", "exit_time")})
    tracked = comparison.get("tracked_through")
    cutoff = min(date.fromisoformat(tracked), today) if tracked else None
    blocks, drift, number = [], set(), 0
    while True:
        number += 1
        lock = folder / f"block-{number:05d}.json"
        dates = _seal(lock, _period(through)) if not lock.exists() else _load(lock)
        if len(dates) != BLOCK or dates != sorted(set(dates)) or date.fromisoformat(dates[0]) <= through:
            raise ValueError("invalid calendar")
        frozen, rosters = [], []
        for key in dates:
            day = date.fromisoformat(key)
            session = get_trading_session(day)
            if day > today or (session and now < session.market_close + timedelta(minutes=20)):
                break
            roster = dict(day=key, calendar_closed=session is None, recorder_gap=key in impaired_days,
                          observed=sorted(live.get(key, []), key=lambda r: (r["time"], r["symbol"], r["side"])))
            paper = _seal(folder / (key + ".paper.json"), roster)
            if paper["day"] != key:
                raise ValueError("misdated prospective roster")
            if (today-day).days <= 365 and roster != paper:
                drift.add(key)
            rosters.append(paper)
            # Opening-history collection can lag by several sessions. Do not freeze
            # a partial sweep or block later prospective paper windows while waiting.
            path = folder / (key + ".json")
            if not path.exists() and (cutoff is None or day > cutoff):
                continue
            current = dict(day=key, ranking=daily.get(key, []), archive_present=key in daily)
            snapshot = _seal(path, current)
            if cutoff and day <= cutoff and current != snapshot:
                drift.add(key)
            if key != snapshot["day"]:
                raise ValueError("misdated validation session")
            frozen.append(snapshot)
        complete = len(frozen) == BLOCK
        blocks.append(dict(number=number, first=dates[0], last=dates[-1], scheduled=BLOCK,
                           sealed=len(frozen), complete=complete, digest=digest([frozen, rosters]),
                           rosters_sealed=len(rosters), waiting_on_archive=len(rosters)-len(frozen),
                           missing_archive=sum(not r["archive_present"] for r in frozen),
                           observed_rosters=sum(bool(r["observed"]) for r in rosters),
                           recorder_gaps=sum(r["recorder_gap"] for r in rosters),
                           paired=_paired(frozen) if complete else None))
        if tier == "fallback" and len(rosters) == BLOCK:
            observed = [r for paper in rosters if not paper["recorder_gap"] for r in paper["observed"]
                        if r["model"] == "competition" and r["rank"] == 1 and r["post_entry"] is False]
            blocks[-1]["forward_leaders"] = dict(Counter(r["outcome"] for r in observed))
            blocks[-1]["positive_closes"] = sum(r["positive_close"] is True for r in observed)
        if len(rosters) < BLOCK:
            break
        through = date.fromisoformat(dates[-1])
    return dict(status="source_changed" if drift else "collecting", promotion_eligible=False,
                policy=policy, locked_at=plan["created"], plan_digest=digest(plan),
                historical_sessions=len(plan["initial_history"]), changed_sessions=sorted(drift), blocks=blocks,
                tracked_through=tracked,
                method="Fixed 20-session windows start after the lock. Missing days remain in place. Only joint "
                       "rank one is compared after the whole period closes. Revisions cannot replace original "
                       "data. Archived bar rankings and contemporaneous paper rosters remain separate. "
                       "These are diagnostics and never confer promotion eligibility.")


def audit(root, comparison, now, recorded, impaired_days=(), *, tier="main"):
    if not comparison or comparison.get("promotion_eligible") is not False or not comparison.get("session_days"):
        return dict(status="waiting_for_history", promotion_eligible=False)
    try:
        return _audit(root, comparison, now, recorded, impaired_days, tier)
    except (ValueError, TypeError, KeyError, AttributeError, OSError, OverflowError) as e:
        return dict(status="invalid", error=type(e).__name__, promotion_eligible=False)
