"""Forward-only fallback comparisons for the two research reports.

Only the independently captured fallback tape supplies picks and market events.
Optional dated fundamentals, headline tags and finalized paper summaries enrich
diagnostics separately and cannot affect an entry or an exit.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
from time import monotonic

from .borrow_evidence import summary as short_summary
from .capture_health import impaired
from .execution_evidence import entry_report_known, fresh, observed_borrow, observed_quote, source_time
from .exits import BRACKET_RULES, FALLBACK_TARGET
from .fallback import FALLBACK_RULES, shadow_slots
from .fallback_capital import BUDGET, BudgetPath
from .fallback_comparison import annotate, compare, finalists, forward_rows, signature_inputs
from .fallback_features import FEATURE_RULES, features
from .research import read_json, write_json
from .schedule import EASTERN, get_trading_session, replay_calendar
from .shadow_replay import DELAYS, metrics
from .shadow_sim import FALLBACK_EXITS, FEE, SLIP, SIDES, Path as Simulation

RULES = f"{FALLBACK_RULES}-{BRACKET_RULES}-capital-v4"
SOURCE = "forward_fallback"
_INPUTS = {"webull_sandbox_scan", "webull_sandbox_stream", "webull_sandbox_rest"}


def _observations(path, session, deadline):
    with path.open("rb") as handle:
        while line := handle.readline(4 * 1024**2 + 1):
            if monotonic() >= deadline:
                raise TimeoutError
            if len(line) > 4 * 1024**2 or not line.endswith(b"\n"):
                raise ValueError("invalid observation")
            row = json.loads(line)
            if (row.get("promotion_eligible") is not False or row.get("rules", FALLBACK_RULES) != FALLBACK_RULES
                    or "source" in row and row["source"] not in _INPUTS
                    or any(row.get(k, False) is not False for k in ("delayed", "synthetic", "inferred"))):
                continue
            when = source_time(row["time"])
            if not when or not session.market_open <= when < session.market_close:
                raise ValueError("invalid fallback receipt")
            yield when.astimezone(EASTERN), row


def _events(row, when):
    for symbol, obs in row.get("borrow", {}).items():
        if obs.get("delayed", False) is False:
            yield dict(obs, symbol=symbol, type="borrow")
    # If two events arrive together, a stop print precedes a possible target.
    for kind in ("trade", "quote"):
        for obs in row.get(kind + "s", ()):
            if (entry_report_known(obs, when, max_age_seconds=30) and obs.get("delayed", False) is False
                    and (kind != "quote" or "last" in obs)):
                yield dict(obs, type=kind)


def _window(when):
    """Fixed decision-time cohorts in US Eastern, never chosen by performance."""
    minutes = when.hour * 60 + when.minute
    if minutes < 585:
        return "09:30-09:45"
    if minutes < 600:
        return "09:45-10:00"
    if minutes < 630:
        return "10:00-10:30"
    if minutes < 660:
        return "10:30-11:00"
    return "11:00-close"


class _Trial:
    """Include later entry books in one pass without moving the original decision."""

    def __init__(self, candidate, arm, post_entry):
        self.candidate = candidate
        self.position = Simulation(candidate, SOURCE, fallback_exit=arm)
        self.capital = BudgetPath(self.position)
        self.delayed = {}
        self.position.row.update(strategy=candidate["strategy"], arm=arm, window=_window(self.position.start),
                                 post_entry=post_entry, contender=candidate["clock"] == "contender")
        if candidate["clock"] == "after_10":
            self.position.row["arm"] = "after_10"
        if candidate.get("ranks") and arm == "bracket":
            # Freeze feature inputs before admitting even the first executable book.
            self.position.row["finalist"] = features(
                candidate["side"], candidate["evidence"], self.position.start, self.position.session,
                price=candidate.get("signal_price"), low=candidate.get("signal_low"), high=candidate.get("signal_high"),
                volume=candidate.get("signal_volume"), spread_pct=candidate.get("scan_spread_pct"),
                seed=candidate["evidence"].get("seed_range") if post_entry else None)
            self.position.row.update(ranks=candidate["ranks"], signal_volume=candidate.get("signal_volume"),
                                     evidence={k: v for k, v in candidate.get("evidence", {}).items()
                                               if k in ("target_score", "close_score", "coverage", "target_room",
                                                        "resilience", "trend", "volume_pulse", "active")})

    def observe(self, event, book):
        if self.candidate.get("watched", True) is False:
            return
        p = self.position
        entered = p.entry is not None
        p.observe(event, _book=book)
        self.capital.observe(event, _book=book)
        if not entered and p.entry and p.policy == "bracket" and "ranks" in p.row:
            for delay in DELAYS:
                start = p.entered + timedelta(seconds=delay)
                if start < p.deadline:
                    trial = Simulation(dict(self.candidate, time=start.isoformat()), SOURCE, fallback_exit="bracket")
                    trial.locate = p.locate
                    self.delayed[str(delay)] = trial, BudgetPath(trial)
        for trial, capital in self.delayed.values():
            if event["time"] < trial.start:
                if (not trial.entry and trial.short and event["type"] == "borrow"
                        and observed_borrow(event, event["time"]) is not None):
                    trial.locate = event
                continue
            trial.observe(event, _book=book)
            capital.observe(event, _book=book)

    def result(self, close):
        result = dict(self.position.result(close), capital=self.capital.result())
        if self.delayed:
            result["entry_delays"] = {
                delay: dict(p.result(close), capital=c.result()) for delay, (p, c) in self.delayed.items()}
        return result


def _replay(path, session, deadline):
    seen, paths = {}, defaultdict(list)
    last_roster = session.market_open
    for when, row in _observations(path, session, deadline):
        if row.get("picks"):
            observed = source_time(row.get("observed_at", when))
            if (when < last_roster or not fresh(observed, when, 60)
                    or type(row.get("post_entry", False)) is not bool
                    or any(type(p.get("watched", True)) is not bool for p in row["picks"])):
                raise ValueError("invalid fallback decision time")
            last_roster = when
            for pick in shadow_slots(row["picks"], when, session, seen):
                strategy = pick["strategy"]
                late = pick["clock"] == "after_10"
                # The delayed-entry comparison takes a new signal, never a future
                # quote on the earlier name. Exit comparisons share the first entry.
                arms = ("bracket",) if late or pick["clock"] == "contender" else FALLBACK_EXITS
                for arm in arms:
                    if arm == "close_only" and strategy != "paradox":
                        continue
                    candidate = dict(pick, time=when.isoformat(), observed_at=observed.isoformat())
                    paths[pick["symbol"]].append(_Trial(candidate, arm, row.get("post_entry") is True))
        for event in _events(row, when):
            event["time"] = when
            # One validation of this received book for all independent arms.
            # No pre-verified quotes can be supplied by the archived JSON.
            book = None
            if event["type"] == "quote":
                book = observed_quote(event, when)
                if book is None:
                    continue
                event["asof"] = book.asof
            for trial in paths.get(event["symbol"], ()):
                trial.observe(event, book)
    results = [trial.result(session.market_close) for cohort in paths.values() for trial in cohort]
    annotate(path, session, results, deadline)
    return results


def _covered(rows, side):
    return {r["time"][:10]: r["net_per_share"] for r in rows
            if r["side"] == side and r["status"] == "closed" and not r["path_gap"]
            and r["borrow"] in ("confirmed", "not_required")}


def _capital_days(rows):
    return {r["time"][:10]: r["capital"] for r in rows if r["capital"]["status"] == "closed"
            and not r["capital"]["path_gap"] and r["borrow"] in ("confirmed", "not_required")}


def _capital(rows):
    covered = list(_capital_days(rows).values())
    opened = [r["capital"] for r in rows if r["capital"]["entry_shares"]]
    result = dict(candidates=len(rows), entries=len(opened), covered_sessions=len(covered),
                  realized_targets=sum(c["realized_target"] for c in covered),
                  target_exits=sum(c["exit"] == "target" for c in covered),
                  net_positive_closes=sum(c["exit"] == "closing_minute" and c["net_usd"] > 0 for c in covered),
                  unresolved=sum(c["status"] != "closed" for c in opened),
                  gapped=sum(c["path_gap"] for c in opened),
                  unverified_or_denied=sum(r["borrow"] not in ("confirmed", "not_required") for r in rows),
                  net_win_rate=sum(c["net_usd"] > 0 for c in covered) / len(covered) if covered else None)
    for key in ("net_per_dollar", "net_per_deployed_dollar", "net_usd", "allocated_fraction"):
        result["mean_" + key] = sum(c[key] for c in covered) / len(covered) if covered else None
    return result


def _compare(rows):
    """At most one observation per market day in each strategy, arm and direction."""
    groups = defaultdict(lambda: defaultdict(list))
    for row in rows:
        if row["contender"]:
            continue
        groups[row["strategy"]][row["arm"]].append(row)
    result = {}
    for strategy, variants in groups.items():
        result[strategy] = {}
        for arm, sample in variants.items():
            report = metrics(sample)
            for side in SIDES:
                net = _covered(sample, side)
                picks = [r for r in sample if r["side"] == side]
                report[side]["post_entry_scans"] = sum(r["post_entry"] for r in picks)
                report[side]["broken_anchors"] = sum(r.get("anchor_lost", False) for r in picks)
                report[side]["capital"] = _capital(picks)
                report[side]["capital_by_time_et"] = {
                    slot: _capital([r for r in picks if r["window"] == slot])
                    for slot in sorted({r["window"] for r in picks})}
                if side == "short":
                    report[side]["short_evidence"] = short_summary(picks)
                report[side]["net_win_rate"] = sum(v > 0 for v in net.values()) / len(net) if net else None
                if arm != "bracket":
                    baseline = [r for r in variants.get("bracket", ()) if r["side"] == side]
                    base = _covered(baseline, side)
                    paired = base.keys() & net.keys()
                    report[side].update(paired_sessions=len(paired), paired_net_delta_per_share=(
                        sum(net[d] - base[d] for d in sorted(paired)) / len(paired) if paired else None))
                    other, initial = _capital_days(picks), _capital_days(baseline)
                    paired = sorted(other.keys() & initial.keys())
                    report[side]["capital"].update(paired_sessions=len(paired), paired_net_delta_per_dollar=(
                        sum(other[d]["net_per_dollar"] - initial[d]["net_per_dollar"] for d in paired)
                        / len(paired) if paired else None))
            result[strategy][arm] = report
    return result


def _signature(path, session):
    stat = path.stat()
    return (f"{RULES}|{BUDGET}|{SLIP}|{FEE}|{session}|{stat.st_size}|{stat.st_mtime_ns}|{stat.st_ctime_ns}"
            f"|{signature_inputs(path)}|{FEATURE_RULES}")


def _checksum(rows):
    return sha256(json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _valid_cache(saved, signature):
    try:
        return (isinstance(saved, dict) and saved.get("signature") == signature
                and saved.get("promotion_eligible") is False and isinstance(saved.get("rows"), list)
                and saved.get("checksum") == _checksum(saved["rows"])
                and all(r.get("promotion_eligible") is False and r.get("source") == SOURCE for r in saved["rows"]))
    except (AttributeError, TypeError, ValueError):
        return False


@replay_calendar()
def build(root: Path, data: Path, now: datetime, *, seconds: float = 30, campaigns=None) -> dict:
    """Cache finished sessions, never publish rates from a partially processed archive."""
    deadline = monotonic() + seconds
    directory, cache = data / "fallback", root / "shadow" / "fallback"
    days, pending, invalid, gaps, rows = 0, [], [], [], []
    today = now.astimezone(EASTERN).date()
    for path in sorted(directory.glob("????-??-??.jsonl"), reverse=True):
        try:
            day = date.fromisoformat(path.stem)
            session = get_trading_session(day)
            if not session or now < session.market_close or (today - day).days > 365:
                continue
            if impaired(data, day):
                gaps.append(path.stem)
                continue
            target = cache / f"{day}.json"
            if any(p.is_symlink() for p in (directory, path, cache.parent, cache, target,
                                            target.with_suffix(".json.tmp"))):
                raise ValueError("unsafe fallback archive")
            signature = _signature(path, session)
            try:
                saved = read_json(target, {})
            except ValueError:
                saved = {}
            if not _valid_cache(saved, signature):
                if monotonic() >= deadline:
                    raise TimeoutError
                results = _replay(path, session, deadline)
                if _signature(path, session) != signature:
                    raise TimeoutError
                saved = dict(signature=signature, promotion_eligible=False, rows=results, checksum=_checksum(results))
                write_json(target, saved, compact=True)
            if impaired(data, day):
                gaps.append(path.stem)
                continue
            rows.extend(saved["rows"])
            days += 1
        except TimeoutError:
            pending.append(path.stem)
        except (ValueError, OSError, TypeError, KeyError, AttributeError, ArithmeticError):
            invalid.append(path.stem)
    status = ("incomplete" if invalid else "processing" if pending else
              "audited" if rows else "incomplete" if gaps else "waiting_for_data")
    audited = rows if status == "audited" else []
    pre = [r for r in audited if not r["post_entry"]]
    post = [r for r in audited if r["post_entry"]]
    return dict(status=status, rules=RULES, promotion_eligible=False, days=days, pending_days=pending,
                invalid_days=invalid, impaired_days=gaps, reference_budget_usd=float(BUDGET),
                target=float(FALLBACK_TARGET), forward_rows=forward_rows(audited), finalists=finalists(audited),
                strategies=_compare(pre), post_entry_strategies=_compare(post),
                competition=compare(pre, campaigns or {}), post_entry_competition=compare(post, {}),
                method="First observed leader per strategy and direction. A fresh 10am comparison requires "
                       "an earlier leader. Decisions after an entry are separate. One-share rates and independent "
                       "full-budget simulations use a 30s first-book deadline, sampled depth, 2 bps slippage and "
                       "$0.005 per share per leg. Capital includes idle cash in net per dollar. Chunks use fresh "
                       "displayed depth, not guaranteed liquidity or a locate for that size. Fixed Eastern time "
                       "windows use decision times. Sessions with recorder interruptions are withheld. "
                       "Rates exclude gaps and unverified borrow. Exit alternatives use "
                       "the same first entry. Paired deltas compare with the 4%/2% bracket on shared days. "
                       "No alternate path contributes an eligible session, logger result or promotion.")
