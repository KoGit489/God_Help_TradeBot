"""Potential alternative orders use separate contemporaneous depth at each checkpoint."""
from copy import deepcopy
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from test_alternative_capture import SESSION, NOW, decision, book

from god_help_tradebot.alternative_capture import AlternativeTape
from god_help_tradebot.decision_trace import DecisionTrace
from god_help_tradebot.paper import OrderSide
from god_help_tradebot.ranking_books import STREAM, capture
from god_help_tradebot.recorder import SessionRecorder


def fixture(tier="main", prepared=False):
    start = NOW if tier == "main" else NOW + timedelta(minutes=20)
    record = decision(start, tier == "fallback")
    record["tier"] = tier
    for row in record["contenders"]:
        row["status"] = "selected" if row["symbol"] == "LEAD" else "viable"
    if prepared:
        record["stages"].pop(0)
    else:
        record["stages"].insert(0, dict(stage="rank", symbol="UP", time=start.isoformat(), book=book("UP", start)))
    tape = AlternativeTape(SESSION)
    for i in (2, 3):
        stamp = start + timedelta(seconds=i)
        tape.add(book("UP", stamp, price=10+i), stamp, STREAM)
    return stamp, record, tape


@pytest.mark.parametrize("tier,prepared", [("main", False), ("main", True), ("fallback", False)])
def test_observe_without_superseding_real_depth_or_creating_market_ticks(tmp_path, tier, prepared):
    when, raw, tape = fixture(tier, prepared)
    recorder = SessionRecorder(tmp_path)
    recorder.shadow = SimpleNamespace(execution_tape=tape)
    recorder.watched = dict.fromkeys(["UNRELATED"])
    recorder.record_selection(when, [], {}, {}, submitted=SimpleNamespace(symbol="LEAD", side=OrderSide.BUY),
                              decision_trace=raw)
    assert list(recorder.watched) == ["LEAD", "UP", "DOWN"]
    row = json.loads(recorder._path_for(when).read_text())
    assert not row["quotes"] and "ranking_books" not in raw
    trace = DecisionTrace(row["decision_trace"], when)
    assert not trace.gaps and trace.entry == raw["entry"]
    if not prepared:
        assert trace.take("rank", "UP", when)[0].bid == 10
    assert trace.take("validate", "UP", when)[0].ask == 12
    assert trace.take("submit", "UP", when)[0].ask == 13
    assert trace.take("submit", "LEAD", when)[0].ask == 10
    assert trace.take("submit", "UP", when)[0] is None and trace.gaps == 1


@pytest.mark.parametrize("damage", ["source", "future", "recycle", "side", "name", "clock", "delayed",
                                     "rank", "tier", "diagnostic", "missing", "rejected"])
def test_invalid_path_preserves_paper_check_and_cannot_repair_a_gap(damage):
    when, raw, tape = fixture()
    raw["ranking_books"] = capture(raw, when, tape)
    extra = raw["ranking_books"]
    record = extra["alternatives"]["UP"]
    first, last = record["stages"]
    if damage == "source":
        first["source"] = "untrusted"
    elif damage == "future":
        last["received"] = (when + timedelta(seconds=1)).isoformat()
    elif damage == "recycle":
        last["book"] = deepcopy(first["book"])
    elif damage == "side":
        record["side"] = "short"
    elif damage == "name":
        last["book"]["symbol"] = "DOWN"
    elif damage == "clock":
        first["time"] = last["time"]
    elif damage == "delayed":
        last["book"]["delayed"] = True
    elif damage == "rank":
        raw["stages"][0]["book"] = None
    elif damage == "tier":
        extra["tier"] = "fallback"
    elif damage == "diagnostic":
        last["promotion_eligible"] = False
    elif damage == "missing":
        record["stages"].pop()
    elif damage == "rejected":
        raw["contenders"][1]["status"] = "book_rejected"
    trace = DecisionTrace(raw, when)
    assert trace.take("submit", "LEAD", when)[0].ask == 10 and not trace.gaps
    assert trace.take("validate", "UP", when)[0] is None
    assert trace.take("submit", "UP", when)[0] is None and trace.gaps == 2


def test_never_wait_for_depth_or_choose_an_older_conflicting_submission():
    when, raw, tape = fixture()
    with tape.lock:
        assert capture(raw, when, tape) is None
    tape.add(book("UP", when, price=8), when, STREAM)
    assert capture(raw, when, tape) is None
    assert capture(raw, when, None) is None
