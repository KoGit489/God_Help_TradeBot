"""Observation-only studies must not promote anything or borrow future evidence."""
from datetime import timedelta
import json

import pytest

import recorded_days as rd
from god_help_tradebot import finalists, selection_audit as sa, shadow_diagnostics as sd, shadow_study
from god_help_tradebot.execution_lab import run_execution_lab
from god_help_tradebot.research import ResearchPipeline, read_json
from god_help_tradebot.shadow_sim import CONFIG
from test_finalists import FIRST, SECOND, THIRD, NOW, at as settled, rows
from test_fallback_study import frame, leader
from test_parallel_sim import BELL, CLOSE, DAY, at

KEY, ASOF = DAY.isoformat(), CLOSE + timedelta(minutes=20)


def path(tier="main", symbol="ABC", side="long", rank=1, **kwargs):
    values = dict(time=at(0).isoformat(), entry_time=at(1).isoformat(), symbol=symbol, side=side,
                  borrow="confirmed" if side == "short" else "not_required", status="closed", path_gap=False,
                  entry="10", exit="target", net_per_share=2., promotion_eligible=False, watched=True)
    if tier == "main":
        values.update(cohort="forward", main=True, rank=rank, source="recorded_books")
    else:
        values.update(strategy="reversal", ranks={"competition": rank}, source="forward_fallback")
    return {**values, **kwargs}


def paper(tier="main", side="long", **kwargs):
    return dict(dict(symbol="ABC", tier=tier, side=side, opened_at=at(4).isoformat(), trigger="closing_minute",
                     realized_pct=2., partial=False), **kwargs)


def check():
    pass


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_sampling_is_precommitted_and_never_replaces_missing_winner(tier, side):
    a = path(tier, "ABC", side, 2)
    b = path(tier, "XYZ", side, 3)
    first = list(sd._nominees([a, b], tier, KEY))
    assert first == list(sd._nominees([b, a], tier, KEY))
    group, winner, n = first[0]
    assert group == "ranks_2_3" and n == 2
    winner.update(path_gap=True, exit="stop")
    later = dict(path(tier, "LATE", side, 2), time=at(2).isoformat())
    assert list(sd._nominees([later, a, b], tier, KEY))[0][1] is winner
    assert sd._observations({KEY: [later, a, b]}, tier)[group] == {
        "sampled_dates": 1, "available": 3, "recording_gap": 1}


def test_excluded_and_overflow_are_reported_even_without_price_path():
    assert sd._observations({KEY: [path(main=False, watched=False)]}, "main")["excluded"]["overflow"] == 1
    fallback = [path("fallback", strategy="paradox", ranks={}), path("fallback", ranks={"competition_long": 1})]
    observed = sd._observations({KEY: fallback}, "fallback")
    assert observed["excluded"]["target"] == observed["outside_joint_three"]["target"] == 1


@pytest.mark.parametrize("kwargs,expected", [
    ({"side": "short", "borrow": "unknown"}, "borrow_unconfirmed"),
    ({"side": "short", "borrow": "denied"}, "borrow_unconfirmed"),
    ({"status": "unresolved"}, "unresolved"), ({"promotion_eligible": True}, "unverified"),
    ({"net_per_share": float("nan")}, "unverified"), ({"entry": "0"}, "unverified"),
    ({"impaired": True}, "recording_gap"), ({"exit": "breakeven"}, "unverified"),
])
def test_unobserved_data_never_counts(kwargs, expected):
    assert sd._coverage(path(**kwargs)) == expected


@pytest.mark.parametrize("change", [
    dict(rank=True), dict(synthetic=True), dict(inferred=True), dict(delayed=True), dict(side="wrong"),
    dict(promotion_eligible=True), dict(source="delayed_reconstruction"), dict(symbol="../ABC"),
])
def test_malformed_inputs_never_grant_eligibility(tmp_path, change):
    audit = finalists.audit(tmp_path, NOW, {}, {}, {})
    out = sd.review(tmp_path, tmp_path, ASOF, [path(**change)], {}, set(), set(), audit, float("inf"))
    assert out["status"] == "invalid" and not out["promotion_eligible"] and "cohorts" not in out


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_entry_comparison_from_first_observation_never_backdates(tier, side):
    early = path(tier, side=side)
    late = path(tier, side=side, entry_time=at(6).isoformat(), exit="stop")
    early["entry_delays"] = {"5": late}
    stats = sd._paper({KEY: paper(tier, side)}, {KEY: [early]}, tier)
    assert stats["entry_time"]["0"]["earlier_targets"] == 1
    assert stats["entry_time"]["5"]["later_stops"] == stats["entry_time"]["5"]["lost"] == 1
    assert stats["entry_time"]["15"]["absent"] == 1
    assert stats["attribution"] == {"different_entry_time": 1}
    late["entry_time"] = at(5).isoformat()
    with pytest.raises(ValueError):
        sd._paper({KEY: paper(tier, side)}, {KEY: [early]}, tier)
    early["time"] = at(5).isoformat()
    assert sd._signal([early], paper(tier, side), tier) is None


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_target_trigger_is_not_full_target_and_stop_is_zero_progress(tier, side):
    target = 30. if tier == "main" else 4.
    tp = paper(tier, side, trigger="take_profit_order", realized_pct=target)
    partial = dict(tp, realized_pct=target - .1)
    stop = dict(tp, realized_pct=-5., trigger="broker_stop_exit")
    close = dict(tp, realized_pct=target / 2, trigger="closing_minute")
    stats = sd._paper({"a": tp, "b": partial, "c": stop, "d": close}, {}, tier)
    assert stats["funnel"] == {"target_trigger": 2, "realized_target": 1, "positive_close_on_miss": 1}
    assert stats["attribution"]["target_trigger_below_full_return"] == 1
    assert stats["gross_close_fraction_per_miss"] == pytest.approx(1 / 6)
    assert sd._deterioration([tp] * 5 + [stop] * 4)["status"] == "collecting"
    assert sd._deterioration([tp] * 5 + [stop] * 5)["status"] == "watch"
    assert sd._deterioration([stop] * 5 + [tp] * 5)["status"] == "no_warning"


def test_miss_diagnosis_requires_same_signal_window():
    base = path(exit="stop")
    assert sd._miss(paper(), base, [base, path(symbol="B", rank=2)], "main") == "same_scan_alternative_target"
    later = path(symbol="B", rank=2, time=at(1).isoformat())
    assert sd._miss(paper(), base, [base, later], "main") == "closing_or_other_exit"
    assert sd._miss(paper(partial=True), base, [], "main") == "incomplete_paper_path"
    assert sd._miss(paper(opened_at=at(1).isoformat()), path(), [], "main") == "same_time_execution_difference"


def test_cross_tier_does_not_replace_the_earliest_unavailable_leader():
    paper_day = {KEY: paper()}
    peers = [path("fallback", side="short", post_entry=True, path_gap=True),
             path("fallback", symbol="OTHER", side="short", post_entry=True, time=at(80).isoformat())]
    groups = sd._cohorts([path()], peers, paper_day, set(), ASOF, check)
    assert groups["main_long"]["other_tier"] == {"post_entry_short": {"sessions": 1, "recording_gap": 1}}
    assert not groups["fallback_short"]["observed"]
    assert groups["fallback_short"]["after_entry"]["first"]["recording_gap"] == 1
    for when, bad in ((ASOF - timedelta(seconds=1), set()), (ASOF, {KEY})):
        result = sd._cohorts([path()], peers, paper_day, bad, when, check)
        assert not result["main_long"]["observed"] and not result["main_long"]["paper"]["sessions"]


def test_complete_prior_blocks_only_and_no_change_to_sealed_inputs(tmp_path):
    finalists.audit(tmp_path, NOW, {}, {}, {})
    observations = rows(FIRST + SECOND + THIRD[:1]) + rows(FIRST + SECOND + THIRD[:1], "short")
    values = {k: observations for k in ("main", "fallback")}
    report = finalists.audit(tmp_path, settled(THIRD[0]), {}, values, {})
    untouched = {p: p.read_bytes() for p in tmp_path.rglob("*.json")}
    result = sa.review(tmp_path, report, check)
    assert not result["promotion_eligible"]
    for tier in ("main", "fallback"):
        for side in ("long", "short"):
            stats = result["tiers"][tier]["sides"][side]
            assert stats["scheduled"] == stats["triples"] == stats["complete"] == 40
            assert stats["disagreements"] == stats["measured_disagreements"] == 40
            assert stats["disagreement_results"]["A_vs_B"]["added_targets"] == 40
            assert stats["target_calibration"]["dates"] == 20
            assert stats["target_calibration"]["candidates"] == 60
            assert stats["market"]["unknown"]["any_target"] == 40
            assert stats["redundancy"]["remaining/safety"]["potential_overlap"]
            assert stats["contributions"]["safety"]["measured_blocks"] == 2
    assert {p: p.read_bytes() for p in tmp_path.rglob("*.json")} == untouched
    next(tmp_path.rglob(FIRST[0] + ".json")).write_text("{}")
    with pytest.raises((KeyError, ValueError)):
        sa.review(tmp_path, report, check)


def test_contributions_and_calibration_have_fixed_comparators():
    sample = rows(FIRST[:1])
    for row, safety in zip(sample, (0., 1., .1)):
        row.update(remaining=.5, safety=safety, persistence=.5, retention=.5)
    stats = sa._contribution([(1, sample)])
    assert stats["safety"]["added_targets"] == stats["safety"]["blocks_improving_targets_and_net"] == 1
    assert stats["persistence"]["changed"] == 0
    assert sa._corr([sample], "remaining", "safety")["correlation"] is None
    sample[1]["safety"] = None
    assert not sa._contribution([(1, sample)])["remaining"]["dates"]
    scored = sa._calibration([("D1", 0., False)] * 3 + [("D2", 1., False)])
    assert scored["brier"] == scored["predicted"] == .5 and scored["observed"] == 0.
    assert scored["fifths"]["0"]["candidates"] == 3 and scored["fifths"]["4"]["dates"] == 1
    with pytest.raises(ValueError):
        sa._calibration([("D1", -1., False)])


@pytest.mark.parametrize("mid,end,width,expected", [
    (0., .1, .2, "quiet"), (1., .1, 2.2, "exceptional"), (.5, .1, 1., "reversing"),
    (.4, .8, 1., "trending_up"), (-.4, -.8, 1., "trending_down"),
    (.1, .2, 1., "volatile"), (0., .1, .5, "mixed"),
])
def test_market_regimes_need_both_complete_premarket_benchmarks(tmp_path, mid, end, width, expected):
    values = [0., 0., mid, mid, mid, end, 80.]
    bars = [dict(time=at(i * 300 - 1800).isoformat(), open=100, close=100 + value, volume=100,
                 high=100 + (width if end >= 0 else 0), low=100 - (width if end < 0 else 0))
            for i, value in enumerate(values)]
    bars[-1].update(high=200)
    for symbol in ("SPY", "QQQ"):
        path = tmp_path / (symbol + "-M5") / "page.json"
        path.parent.mkdir()
        path.write_text(json.dumps(dict(source="Webull OpenAPI", adjustment="unadjusted", bars=bars)))
        outcome = sa._regime(sa.SelectionArchive(tmp_path), KEY)
        assert outcome == ("unknown" if symbol == "SPY" else expected)


def test_diagnostics_publish_in_both_researchers_without_promotion(tmp_path):
    root, data = tmp_path / "research", tmp_path / "data"
    pick = dict(leader(), evidence=dict(joint_rank=1, side_rank=1))
    raw = rd.write_lines(data / "fallback", DAY,
                         [frame(0, [pick], [("ABC", 10)]), frame(1, books=[("ABC", 10.5)])])
    before = raw.read_bytes()
    summary = shadow_study.refresh(root, data, ASOF)
    diag = summary["selection_diagnostics"]
    assert diag["status"] == "collecting" and not diag["promotion_eligible"]
    assert diag["cohorts"]["fallback_long"]["observed"]["first"]["target"] == 1
    pipeline = ResearchPipeline(root, data)
    pipeline.initialize(CONFIG)
    pipeline.run(ASOF)
    run_execution_lab(root, data, CONFIG, ASOF, lambda *args: None, budget_seconds=15, starting_cash=10_000)
    for name in ("strategy-lab", "report"):
        assert read_json(root / (name + ".json"))["parallel_research"]["selection_diagnostics"] == diag
    assert raw.read_bytes() == before and not (root / "promotion.json").exists()
    raw.write_bytes(before + b"\n")
    args = (root, data, ASOF, [], {}, set())
    trials = summary["finalist_research"]
    assert sd.review(*args, set(), trials, float("inf"))["status"] == "invalid"
    assert sd.review(*args, {"fallback"}, trials, float("inf"))["status"] == "waiting_for_inputs"
    assert sd.review(*args, set(), trials, 0)["status"] == "deferred"


@pytest.mark.parametrize("pending", [set(), {"fallback"}])
def test_paper_watch_is_independent_of_shadow_backlog_and_observational(tmp_path, pending):
    from god_help_tradebot import supervisor
    from god_help_tradebot.maintenance_io import save

    root, data = tmp_path / "research", tmp_path / "data"
    report = finalists.audit(root, NOW, {}, {}, {})
    records = {k: paper("fallback", "short", trigger="take_profit_order" if i < 5 else "broker_stop_exit",
                        realized_pct=4.1 if i < 5 else -2.) for i, k in enumerate(FIRST[:10])}
    diag = sd.review(root, data, ASOF, [], records, set(FIRST[:5]), pending, report, float("inf"))
    assert diag["watch"] == ["fallback_short"]
    assert diag["deterioration"]["fallback_long"]["status"] == "collecting"
    if not pending:
        paper_stats = diag["sealed_blocks"]["paper_context"]["fallback_short"]["unknown"]
        assert paper_stats["sessions"] == 10 and paper_stats["targets"] == paper_stats["stops"] == 5
    summary = root / "shadow" / "summary.json"
    diag["watch"].append("unexpected")
    save(summary, dict(generated_at=ASOF.isoformat(), status="audited", selection_diagnostics=diag))
    findings, metrics = supervisor.reports(tmp_path, ASOF)
    assert metrics["parallel"]["watch"] == ["fallback_short"]
    item, = [f for f in findings if f["code"] == "selection_watch"]
    assert item["severity"] == "info" and "unexpected" not in str(item)
    assert item["code"] not in supervisor.ACTION
    assert not (tmp_path / "maintenance" / "request.json").exists()
    later, metrics = supervisor.reports(tmp_path, ASOF + timedelta(hours=2))
    assert "watch" not in metrics["parallel"]
    assert all(f["code"] != "selection_watch" for f in later)


def test_cross_tier_transition_matrix_requires_identical_disjoint_test_dates():
    from god_help_tradebot.validation_health import forecast
    from test_joint_research import metric

    def part(days):
        return dict(days=days, baseline=metric(days, include_fallback=True), candidate=metric(days, 2.))

    start = part(FIRST[:5])
    holdout = part(FIRST[5:10])
    live = part(SECOND[:5])
    # A same-count swap across dates must still show a lost day and a new fill.
    for side, missing in (("baseline", 0), ("candidate", 1)):
        key = live["days"][missing]
        live[side] = metric([d for d in live["days"] if d != key])
        live[side]["by_day"][key] = dict(net_pnl=0, trades=0)
    state = dict(tier="recorded", walk_forward=[start], holdout=holdout, shadow=live, stress=[holdout])
    report = forecast(state)["tier_transitions"]
    assert report["promotion_eligible"] is False and report["status"] == "observed"
    assert set(report["stages"]) == {"walk_forward", "holdout", "shadow"}
    cell = report["stages"]["holdout"]["matrix"]["fallback_long_to_main_long"]
    assert cell == dict(dates=1, net_change=1., baseline_targets=1, candidate_targets=1)
    assert report["stages"]["shadow"]["lost_dates"] == report["stages"]["shadow"]["added_dates"] == 1
    assert "tier_transitions" not in forecast(dict(state, tier="historical"))
    state["walk_forward"].append(start)
    assert sa.transitions(state)["status"] == "unverified"
    state["walk_forward"].pop()
    del live["candidate"]["by_day"][live["days"][1]]
    assert sa.transitions(state)["status"] == "unverified"


def test_older_roster_without_ordinal_is_withheld_instead_of_replaced(tmp_path):
    audit = finalists.audit(tmp_path, NOW, {}, {}, {})
    old = path()
    del old["rank"]
    control = path(symbol="LATE", time=at(4).isoformat())
    report = sd.review(tmp_path, tmp_path, ASOF, [old, control], {}, set(), set(), audit, float("inf"))
    assert report["unranked_dates"] == report["excluded_dates"] == 1
    assert not report["cohorts"]["main_long"]["observed"]
