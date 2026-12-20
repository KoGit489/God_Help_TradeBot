"""All additional measurements are diagnostics or strictly additive validation checks."""
from datetime import date, datetime, timedelta
import json
import pytest

from god_help_tradebot.validation_health import clusters, forecast, power, execution_fit
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.research import read_json
from test_refinement_audit import setup, run


def paired(values):
    days = [str(date(2025,1,6) + timedelta(days=i)) for i in range(len(values))]
    return dict(baseline=dict(by_day={day:dict(net_pnl=0.) for day in days}),
                candidate=dict(by_day={day:dict(net_pnl=x) for day,x in zip(days,values)}))


def test_strong_week_cannot_hide_otherwise_failing_research():
    lucky = clusters([paired([20]*7 + [-1]*28)], "test")
    assert lucky["without_best_week"] < 0 and not lucky["passed"]
    stable = clusters([paired([2]*35)], "test")
    assert stable["passed"] and stable["weeks"] == 5
    assert stable == clusters([paired([2]*35)], "test")
    assert not clusters([paired([3]*14)], "test")["passed"]
    assert not clusters([paired([3]*28)]*2, "test")["passed"]


def test_progress_does_not_grant_evidence_or_trust_ineligible_days():
    report = forecast({"recorded":dict(eligible_days=3, completed_days=30)})
    assert report["promotion_eligible"] is False
    assert report["counts"]["eligibility"]["additional_sessions_at_observed_rate"] == 70
    assert report["counts"]["baseline"]["required"] == 58
    assert report["counts"]["baseline"]["additional_sessions_at_observed_rate"] is None
    assert all(r["sessions_per_five"] is None for r in report["replay_mix"].values())


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_shadow_coverage_cannot_be_inferred_from_unpaired_sessions(tier):
    def arm(k):
        return dict(logger_evidence=dict(rows=[dict(day=i+k, main=tier=="main") for i in range(10)]))
    report = forecast(dict(ranking_tier=tier, shadow=dict(days=list(range(59)), paired_trades=10,
                                                          baseline=arm(0), candidate=arm(2))))
    assert report["counts"]["ranking_pairs"]["current"] == 8
    assert report["impossible_in_remaining_shadow"] == ["ranking_pairs"]


def test_power_study_reports_limits_and_never_promotes():
    study = power()
    assert study["promotion_eligible"] is False
    assert study["simulations_per_case"] >= 4000
    assert all(row["first_rollback_sign_pass"] == 0 for row in study["scenarios"] if row["discordant"] == 10)
    assert study["scenarios"][-1]["first_rollback_sign_pass"] > .95
    assert all(row["promotion_sign_pass"] < .005 for row in study["scenarios"] if row["favorable_probability"] == .5)


def test_late_directional_evidence_cannot_create_a_second_holdout_period():
    arm = dict(logger_evidence=dict(rows=[dict(main=True,direction="short",day="2026-11-27")]))
    report = forecast(dict(walk_forward=[],holdout=dict(baseline=arm,candidate=arm),
                           shadow=dict(days=["2026-12-10"],paired_trades=1)))
    assert "baseline_fallback_long_prior_period" in report["impossible_in_remaining_shadow"]
    assert report["direction_requirements"]["baseline_main_short"]["additional_minimum"] == 4
    assert report["paired_volume_wait_sessions"] is None


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("short", [False, True])
def test_real_journal_shape_from_fake_sdk_reconciliation(tmp_path, fallback, short):
    from test_execution_guard import fixture, accepted_without_receipt
    loop, session, api, clock = fixture(tmp_path)
    if fallback:
        clock[0] = clock[0].replace(hour=10)
    accepted_without_receipt(tmp_path,loop,api,session,short=short,fallback=fallback)
    loop.run_once()
    stamp = clock[0].isoformat()
    day = stamp[:10]
    simulated = dict(event="filled", fallback=fallback, side="SHORT" if short else "BUY", symbol="TEST",
                     at=stamp, first_fill=stamp, quantity=10, filled_quantity=10, fill_price=10.)
    result = execution_fit(tmp_path/"equity_performance.orders.log",{day:simulated},[day])
    assert result["matched"] == 1, result


@pytest.mark.parametrize("side", ["BUY","SHORT"])
@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("event", ["filled", "rejected", "uncertain", "other_size", "canceled", "wrong_time"])
def test_first_order_fit_is_paired_and_has_no_effect_on_orders(tmp_path, side, fallback, event):
    path = tmp_path/"journal"
    start = datetime(2026,12,18,11,1,tzinfo=EASTERN)
    day = str(start.date())
    initial = dict(at=start.isoformat(), symbol="PAPER", side=side, fallback=fallback, quantity=100,
                   client_order_id="id", role="ENTRY", filled_quantity=0, event="intent")
    replay = dict(initial, event="filled", first_fill=start.isoformat(), fill_price=10., filled_quantity=100)
    times = lambda n:(start+timedelta(seconds=n)).isoformat()
    events = [initial, dict(initial, event="accepted", at=times(1))]
    if event in ("filled", "other_size", "wrong_time", "canceled"):
        events.append(dict(initial,event="partial",at=times(3),filled_quantity=20,fill_price="10.00"))
        events.append(dict(initial,event="canceled" if event=="canceled" else "filled",
                           at=times(4),filled_quantity=20 if event=="canceled" else 100,fill_price="10.01"))
    else:
        events.append(dict(initial, event=event, at=times(3)))
    if event == "other_size":
        replay["quantity"] = 101
    if event == "wrong_time":
        replay["at"] = times(40)
    path.write_text("".join(json.dumps(row)+"\n" for row in events))
    before = path.read_bytes()
    result = execution_fit(path, {day:replay}, [day,day])
    assert result["promotion_eligible"] is False and path.read_bytes() == before
    if event in ("other_size","uncertain","wrong_time"):
        assert result["matched"] == 0 and result["groups"] == {}
    else:
        assert result["matched"] == 1
        sample = result["groups"][("fallback_" if fallback else "main_")+("long" if side=="BUY" else "short")]
        if event == "rejected":
            assert sample["rejection_error"]["mean"] == 1 and "adverse_price_bps" not in sample
        else:
            assert sample["observed_delay_error_s"]["mean"] == 3
            assert sample["partial_error"]["mean"] == 1
            assert sample["adverse_price_bps"]["mean"] == pytest.approx(10 if side=="BUY" else -10)
            if event == "canceled":
                assert sample["fill_fraction_error"]["mean"] == pytest.approx(-.8)


@pytest.mark.parametrize("contents", ["{", "null", "[]", '{"role":"ENTRY"}'])
def test_unverified_journal_cannot_produce_estimates(tmp_path,contents):
    path = tmp_path/"journal"
    path.write_text(contents)
    assert execution_fit(path, {}, [])["status"] == "unverified_journal"


@pytest.mark.parametrize("tier", ["main", "fallback"])
def test_missed_review_recreated_on_original_dates_once_and_late_action_forbidden(tmp_path, tier):
    pipe, loop, now, days, calls = setup(tmp_path,tier)
    report = run(pipe,now,days,41)
    assert report["late_review"] == {"trial":1,"status":"revert","actionable":False}
    assert report["status"] == "collecting"
    path = pipe.root/"continuity"/report["identity"][:20]/"review-000001.json"
    late = read_json(path)
    assert late["late"] and not late["actionable"]
    assert len(calls)==4 and calls[-1][0][-1]==days[39].isoformat()
    assert "late_review" not in run(pipe,now,days,41) and len(calls)==4
    assert loop.performance_store.data["execution_refinements"]["active"]["confirmed"]
