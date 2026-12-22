"""Ranking promotion must survive disjoint paired execution trials for its own tier."""
from copy import deepcopy

import pytest
import recorded_days as rd

from god_help_tradebot import ranking_evidence as gate
from god_help_tradebot.logger_evidence import LOGGER_RULES, summarize


def _row(day, index, tier, *, challenger):
    main = index % 4 < 2
    hit = challenger or main != (tier == "main") or index // 4 > 0
    row = dict(day=day, main=main, symbol=("ALT" if challenger else "BASE") + day.replace("-", ""),
               direction="long" if index % 2 == 0 else "short", win=True, on_list=True if main else None,
               top3=True if main else None, realized_target=hit, net_pnl=20. if challenger else 10.)
    if main:
        row.update(target=hit, stopped=False)
    else:
        row.update(profile="fallback_reversal", exit_trigger="take_profit_order" if hit else "closing_minute")
    if not hit:
        row.update(closing_minute_fill=True, entry_dollars=1000.)
    return row


def _result(rows):
    return dict(logger_evidence=dict(rules=LOGGER_RULES, rows=rows, **summarize(rows)), trades=len(rows),
                by_day={row["day"]: dict(trades=1, net_pnl=row["net_pnl"]) for row in rows})


def _parts(tier):
    dates = [day.isoformat() for day in rd.trading_days(100)]
    return [{arm: _result([_row(day, i, tier, challenger=arm == "candidate")
                           for i, day in enumerate(dates[start:start+20])])
             for arm in ("baseline", "candidate")} for start in range(0, 100, 20)]


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_exact_sign_evidence_counts_changed_picks_at_most_once_per_date(tier):
    trials = _parts(tier)
    result = gate.assess(tier, trials)
    assert result["passed"] and result["winning_names"] == result["gained"] == 10
    assert result["lost"] == 0 and result["adjusted_tail"] == pytest.approx(43 / 1024)
    assert result["improved_prior_periods"] == 4
    assert all(p["paired"] == p["changed"] == 10 for p in result["periods"])
    assert gate.training_improved(tier, trials[0]["baseline"], trials[0]["candidate"])
    other = "fallback" if tier == "main" else "main"
    assert not gate.assess(other, trials)["passed"]
    assert not gate.training_improved(other, trials[0]["baseline"], trials[0]["candidate"])
    # A profitable close or a trigger with a fill shortfall cannot get target credit.
    rows = trials[0]["candidate"]["logger_evidence"]["rows"]
    row = next(r for r in rows if r["main"] == (tier == "main"))
    if tier == "main":
        row["target"] = False
    else:
        row.update(realized_target=False, closing_minute_fill=False, entry_dollars=1000.)
    trials[0]["candidate"] = _result(rows)
    too_few = gate.assess(tier, trials)
    assert not too_few["passed"] and too_few["adjusted_tail"] == pytest.approx(43 / 512)


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_shadow_stopping_rule_uses_counts_and_tier_only(tier):
    shadow = _parts(tier)[-1]
    base, candidate = shadow["baseline"], shadow["candidate"]
    assert gate.enough_shadow(tier, base, candidate)
    # Recreate the controller's pre-final-day prefix using only the fields
    # available during revalidation of the stopping rule.
    by_tier = [r for r in candidate["logger_evidence"]["rows"] if r["main"] == (tier == "main")]
    counts = dict(logger_evidence=dict(rows=[dict(day=r["day"], main=r["main"]) for r in by_tier]))
    assert gate.enough_shadow(tier, base, counts)
    counts["logger_evidence"]["rows"][-1] = counts["logger_evidence"]["rows"][0]
    assert not gate.enough_shadow(tier, base, counts)
    assert not gate.enough_shadow(tier, counts, {})


@pytest.mark.parametrize("fault", ["bad_period", "overlap", "lost_fill", "diagnostic", "bar_data",
                                    "nonfinite", "forged_hits", "missing_side", "unknown_symbol"])
def test_corrupt_or_ineligible_evidence_cannot_promote(fault):
    trials = _parts("main")
    first = trials[0]
    cand = first["candidate"]
    rows = cand["logger_evidence"]["rows"]
    if fault == "bad_period":
        trials.pop(0)
    elif fault == "overlap":
        trials[-1] = trials[-2]
    elif fault == "lost_fill":
        first["candidate"] = _result(rows[1:])
        first["candidate"]["by_day"][rows[0]["day"]] = dict(net_pnl=0., trades=0)
    elif fault == "diagnostic":
        cand["logger_evidence"]["promotion_eligible"] = False
    elif fault == "bar_data":
        first["promotion_eligible"] = False
    elif fault == "nonfinite":
        rows[0]["net_pnl"] = float("inf")
    elif fault == "forged_hits":
        rows[0]["target"] = 1
    elif fault == "missing_side":
        del rows[0]["direction"]
    elif fault == "unknown_symbol":
        rows[0]["symbol"] = ""
    assert gate.assess("main", trials)["passed"] is False


def test_a_main_opportunity_displaced_to_fallback_cannot_be_counted_as_a_main_target():
    trials = _parts("main")
    candidate = trials[-1]["candidate"]
    rows = candidate["logger_evidence"]["rows"]
    rows[0].update(main=False, on_list=None, top3=None, exit_trigger="take_profit_order", profile="fallback")
    trials[-1]["candidate"] = _result(rows)
    result = gate.assess("main", trials)
    assert not result["passed"]
    assert result["periods"][-1]["paired"] == 9 and result["gained"] == 9
    assert not gate.enough_shadow("main", trials[-1]["baseline"], trials[-1]["candidate"])


@pytest.mark.parametrize("problem", ["concentrated", "same_name", "no_shadow_gain", "stops", "one_day"])
def test_aggregate_profit_alone_cannot_qualify_an_order(problem):
    trials = _parts("fallback")
    for part in trials:
        rows = part["candidate"]["logger_evidence"]["rows"]
        previous = part["baseline"]["logger_evidence"]["rows"]
        for i, row in enumerate(rows):
            if row["main"]:
                continue
            if problem == "concentrated":
                row["symbol"] = "SINGLE"
            elif problem == "same_name":
                row["symbol"] = previous[i]["symbol"]
            elif problem == "stops" and i == 6:
                row.update(exit_trigger="broker_stop_exit", realized_target=False, net_pnl=-3., win=False)
            elif problem == "no_shadow_gain" and part is trials[-1]:
                rows[i] = deepcopy(previous[i])
            elif problem == "one_day":
                row["net_pnl"] = 1000. if part is trials[-1] and i == 2 else previous[i]["net_pnl"]
        part["candidate"] = _result(rows)
    assert not gate.assess("fallback", trials)["passed"]
