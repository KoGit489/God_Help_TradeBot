"""The actual paper submission clocks bound independent rechecks for subsequent chunks."""
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest

from god_help_tradebot.alternative_capture import AlternativeTape
from god_help_tradebot.backtest import ExecutionStress, run_research_backtest
from god_help_tradebot.decision_trace import DecisionTrace
from god_help_tradebot.paper import OrderSide
from god_help_tradebot.ranking_books import STREAM
from god_help_tradebot.recorded_history import decision_timeline
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.schedule import get_trading_session
from test_fallback import at, snap
from test_ranking_runtime import config
from test_session_integration import book

SYMBOLS = ("AA", "BB", "CC")


def moment(i):
    return at(15) + timedelta(seconds=i)


def depth(symbol, i, price=10.18):
    return book(moment(i), price=price, symbol=symbol)


def check(stage, symbol, i):
    return dict(stage=stage, symbol=symbol, time=moment(i).isoformat(),
                book=SessionRecorder._quote_to_dict(depth(symbol, i)))


def recording(directory):
    # Three continuations. The original execution score favors AA, while CC
    # has a stronger last-minute volume pulse and wins momentum persistence.
    session = get_trading_session(moment(0).date())
    tape = AlternativeTape(session)
    recorder = SessionRecorder(directory)
    recorder.shadow = SimpleNamespace(execution_tape=tape)
    for minute, price in ((13, 10.01), (14, 10.08), (15, 10.18)):
        snapshots = [snap(price, minute, s, volume=(2_000_000 if s != "CC" else 200_000)
                          + 10_000 * minute + (10_000 if s == "CC" and minute == 15 else 0))
                     for s in SYMBOLS]
        recorder.record_step(at(minute), snapshots, [])
        if minute < 15:
            empty = dict(version=1, tier="main", stages=[], entry=None, contenders=[])
            recorder.record_selection(at(minute), [], {}, {}, decision_trace=empty)

    def stream(*times):
        for i in times:
            tape.add(SessionRecorder._quote_to_dict(depth("CC", i)), moment(i), STREAM)

    entry = dict(symbol="AA", side="BUY", fallback=True, quantity=980)
    submitted = SimpleNamespace(symbol="AA", side=OrderSide.BUY)
    contenders = [dict(symbol=s, rank=i + 1, side="long", status="viable" if i else "selected")
                  for i, s in enumerate(SYMBOLS)]
    stages = [check("rank", s, i) for i, s in enumerate(SYMBOLS)]
    stages.extend([check("validate", "AA", 3), check("submit", "AA", 4)])
    decision = dict(version=1, tier="fallback", entry=entry, stages=stages, contenders=contenders)
    stream(3, 4)
    recorder.record_selection(moment(4), [depth("AA", 4), depth("BB", 1), depth("CC", 2)], {}, {},
                              submitted=submitted, decision_trace=decision)
    assert recorder.allocation_nominees(moment(5), "AA") == ("CC",)
    assert not recorder.allocation_nominees(moment(5), "BB")
    assert not recorder.allocation_nominees(moment(5) + timedelta(days=1), "AA")

    for i in (5, 8, 11, 14, 17, 20, 23):
        # Only actual later polls can fill these orders.
        recorder.record_step(moment(i), [], [depth(s, i, 10.65 if i >= 17 else 10.18) for s in SYMBOLS])
        if i not in (5, 8):
            continue
        stages = [check("allocation", "AA", i)]
        choice = None
        stream(i)
        if i == 5:
            stages.append(check("submit", "AA", i + 1))
            choice = dict(entry, quantity=19)
            stream(i + 1)
        row = dict(version=1, tier="allocation", entry=choice, stages=stages, contenders=[])
        recorder.record_selection(moment(i + 1), [depth("AA", i + int(i == 5))], {}, {}, allocation=True,
                                  submitted=submitted if choice else None, decision_trace=row)
    assert list(recorder.watched) == list(SYMBOLS)
    rows = [json.loads(line) for line in recorder._path_for(moment(0)).read_text().splitlines()]
    return list(decision_timeline(rows))


def test_full_recorded_fallback_switch_replays_remaining_budget_without_new_fill_ticks(tmp_path):
    steps = recording(tmp_path / "data")
    assert all([q["symbol"] for q in row["quotes"]] == ["AA"] for row in steps if row.get("allocation_check"))
    for arm, expected in ((0, "AA"), (4, "CC")):
        result = run_research_backtest(steps, config("fallback", arm), tmp_path / str(arm),
                                       ExecutionStress(slippage_bps=0, fee_per_share=0),
                                       starting_cash=10_180, recorded=True)
        assert result["trades"] == 1 and result["trade_keys"][0].startswith(expected + ":long:")
        assert result["entry_limits"]["fallback"]["fully_filled"] == 2
        assert result["traded_notional"] == pytest.approx(999 * 10.18)
        assert not result["decision_audit"]["gaps"] and not result["entry_quote_gaps"]
        assert not result["open_exposure"] and not result["errors"]


@pytest.mark.parametrize("damage", ["orphan", "renamed", "direction", "changed_tier", "prior_campaign",
                                    "stale", "overlap", "late", "duplicate", "missing", "resubmission"])
def test_allocation_rejects_unobserved_alternatives_and_preserves_actual_books(tmp_path, damage):
    entry, chunk, final = [r["decision_trace"] for r in recording(tmp_path) if r.get("decision_trace", {}).get("stages")]
    prior = DecisionTrace(entry, moment(4)).allocation_context
    assert prior
    extra = chunk["ranking_books"]
    rows = extra["alternatives"]
    first, last = rows["CC"]["stages"]
    if damage == "orphan":
        prior = None
    elif damage == "renamed":
        rows["BB"] = rows.pop("CC")
    elif damage == "direction":
        rows["CC"]["side"] = "short"
    elif damage == "changed_tier":
        chunk["entry"]["fallback"] = False
    elif damage == "prior_campaign":
        extra["initial_submit_at"] = moment(1).isoformat()
    elif damage == "stale":
        first["book"]["asof"] = moment(4).isoformat()
    elif damage == "overlap":
        prior = DecisionTrace(entry, moment(5)).allocation_context
    elif damage == "late":
        first["received"] = moment(6).isoformat()
    elif damage == "duplicate":
        last["book"] = first["book"]
    elif damage == "missing":
        rows["CC"]["stages"].pop()
    elif damage == "resubmission":
        # This final budget-only checkpoint must not grow a second stage.
        final["ranking_books"]["alternatives"]["CC"]["stages"].append(last)
        prior = DecisionTrace(chunk, moment(6), allocation=True, allocation_context=prior).allocation_context
        assert prior
        chunk = final
    trace = DecisionTrace(chunk, moment(9), allocation=True, allocation_context=prior)
    assert trace.take("allocation", "AA", moment(9))[0].symbol == "AA" and not trace.gaps
    assert not trace.alternate_symbols and not trace.allocation_context
    assert trace.take("allocation", "CC", moment(9))[0] is None and trace.gaps == 1
