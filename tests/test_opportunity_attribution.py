from god_help_tradebot.opportunity import decision_context, report
from god_help_tradebot.schedule import get_trading_session
from test_parallel_sim import DAY, at

DATE = DAY.isoformat()
SESSION = get_trading_session(DAY)


def trace(seconds=1, *, entry=True):
    data = dict(version=1, tier="main", contenders=[
        dict(symbol="BBB", side="short", side_rank=2, status="not_examined"),
        dict(symbol="ABC", side="short", side_rank=1, status="selected"),
        dict(symbol="DDD", side="long", side_rank=1, status="trend_rejected")],
        entry=dict(symbol="ABC", side="SHORT", fallback=False, quantity=47) if entry else None)
    return at(seconds), dict(decision_trace=data)


def shadow(symbol, side="short", **kwargs):
    base = dict(symbol=symbol, side=side, time=at(0).isoformat(), cohort="forward",
                entry_time=at(1).isoformat(), status="closed", exit="target", reach_ready=True,
                borrow="confirmed" if side == "short" else "not_required", path_gap=False)
    return dict(base, **kwargs)


def test_stage_outcomes_match_side_time_and_fills():
    ctx = decision_context([(at(-5), dict(snapshots=[dict(symbol="ABC")])), trace(),
                            (at(4), dict(snapshots=[dict(symbol="LATE")]))], SESSION, at(10))
    assert ctx["discovered"] == ["ABC"] and "quantity" not in str(ctx)
    paths = [shadow("ABC"), shadow("BBB"), shadow("DDD", "long"), shadow("GGG", borrow="unknown"),
             shadow("CCC", reach_ready=False), shadow("AAA", path_gap=True), shadow("LATE", time=at(2).isoformat())]
    paper = dict(symbol="ABC", side="short", tier="main", opened_at=at(2).isoformat(), trigger="broker_stop_exit")
    comparison = dict(forward_rows=[dict(day=DATE, model="expanded", side="short", symbol=s, outcome="target")
                                    for s in ("ABC", "BBB")])
    out = report(paths, {DATE: ctx}, {DATE: paper}, comparison)
    assert not out["promotion_eligible"] and out["decision_sessions"] == 1
    short = out["by_side"]["short"]
    assert short["covered"] == 4 and short["covered_sessions"] == 1
    assert short["matched_entry_timing"] == {"paper_later": 1}
    assert short["expanded_bar_targets"] == {"absent_from_recorded_scans": 1, "shadow_target": 1}
    assert short["stages"] == {"paper_stop_exit": 1, "another_pick_submitted": 1,
                               "range_history_missing": 1, "observed_after_submission": 1}
    assert short["first_side_rank"]["2"] == 1 and out["by_side"]["long"]["stages"] == {"trend_rejected": 1}
    for other in ({}, {DATE: dict(paper, tier="fallback")}, {DATE: dict(paper, side="long")}):
        result = report(paths, {DATE: ctx}, other, comparison)
        assert result["by_side"]["short"]["stages"]["submitted_without_linked_paper_result"] == 1
    assert not report(paths, {DATE: ctx}, {}, comparison, [DATE])["by_side"]["short"]["covered"]


def test_preopen_late_or_missing_checks_never_infer_a_decision():
    for steps in ([trace(-1)], [trace(300)], [trace(10)], [(at(1), {"decision_trace": "broken"})]):
        ctx = decision_context(steps, SESSION, at(9))
        out = report([shadow("ABC"), shadow("X", cohort="archived_scan")], {DATE: ctx}, {}, {})
        assert out["by_side"]["short"]["stages"] == {"no_decision_evidence": 1}
    assert decision_context([trace(270)], SESSION, at(290))["submitted"]["symbol"] == "ABC"
