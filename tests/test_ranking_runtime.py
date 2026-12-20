"""The promoted rankers only reorder qualified paper choices, including in replay."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
import json
from types import SimpleNamespace

import pytest

from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.decision_trace import DecisionTrace
from god_help_tradebot.fallback import FallbackPick
from god_help_tradebot.monitor import LoopSummary, MonitorLoop
from god_help_tradebot.paper import PaperBroker
from god_help_tradebot.ranking_fit import _encode
from god_help_tradebot.ranking_runtime import fallback_choice, main_choice, main_inputs
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.screen import ProfiledCandidate, RankedCandidate
from god_help_tradebot.state import EquityPerformanceStore
from test_fallback import at, snap
from test_session_integration import book


def model(tier, through="2025-01-30"):
    low = dict(target=.2, stop=.5, expected_net=-.01, positive_close=.2, target_fraction=.1)
    high = dict(target=.7, stop=.1, expected_net=.01, positive_close=.8, target_fraction=.5)
    table = {side: dict(days=20, symbols=6, cells={"0": low, "1": high}) for side in ("long", "short")}
    return _encode(tier, table, through, "a"*64, "b"*64, ["c"*64])


def config(tier, arm):
    return replace(regular_session_strategy(BotConfig()), **{
        tier + "_ranking": arm, tier + "_rank_model": model(tier) if arm in (3, 5, 6) else ""})


def opening(side):
    sign = 1 if side == "long" else -1
    profile = "momentum" if sign > 0 else "loser"
    picks = {}
    for i, name in enumerate(("AA", "BB", "CC", "DD")):
        good = i >= 2
        s = snap(10, 0, name, prior_session_range=90 if good else 25, premarket_range=80 if good else 30,
                 day_high=10.1 if good else 14, day_low=9.9 if good else 6, live_quote_available=False,
                 open_price=10-sign if good else 10+sign, change_percent=12*sign if good else -.1*sign)
        picks[name, profile] = ProfiledCandidate(RankedCandidate(s, .9 - .1*i), profile)
    return picks


def fallbacks(side):
    sign = 1 if side == "long" else -1
    picks = []
    for i, name in enumerate(("AA", "BB", "CC")):
        good = i == 2
        s = snap(10, 15, name, volume=2_000_000, day_high=10.1 if good else 14, day_low=9.9 if good else 6)
        signals = dict(active=True, prior_session_range=30 if good else 5, trend=sign if good else -sign,
                       long_drawdown=.001 if good else .06, short_drawdown=.001 if good else .06,
                       sampled_low=9., sampled_high=11., matched_volume=1)
        picks.append(FallbackPick(s, side, "continuation", .9 - .1*i, signals))
    return picks


@pytest.mark.parametrize("side", ["long", "short"])
@pytest.mark.parametrize("arm", range(1, 7))
def test_each_arm_can_select_a_lower_rank_in_both_tiers(arm, side):
    ranked = opening(side)
    work = list(ranked)
    winner = main_choice(work, ranked, lambda _: 0, config("main", arm), at(-3))
    assert winner == work[2]
    assert list(ranked) == work  # The shadow roster retains its original order
    viable = [(p.score, p) for p in fallbacks(side)]
    assert fallback_choice(viable, config("fallback", arm), at(15)) == viable[2]


def test_model_clock_identity_and_corrupt_model_are_fail_closed():
    ranked = opening("long")
    base = config("main", 6)
    for value in ("", model("fallback"), model("main", "2025-11-28"), model("main", "2025-12-01"),
                  model("main").replace("0.7", "0.9"), "{}"):
        policy = replace(base, main_rank_model=value)
        assert main_choice(list(ranked), ranked, lambda _: 0, policy, at(0)) is None
    # A is the incumbent. Neither it nor inactive tiers may rewrite a selection.
    for policy in (config("main", 0), config("fallback", 4), replace(base, timed_trailing_mode=False)):
        assert main_choice(list(ranked), ranked, lambda _: 0, policy, at(0)) is None


def test_missing_input_priority_class_or_duplicates_cannot_force_a_switch():
    ranked = opening("short")
    work = list(ranked)
    policy = config("main", 1)
    assert main_choice(work, ranked, lambda k: k == work[0], policy, at(0)) is None
    assert main_choice(work[:2], ranked, lambda _: 0, policy, at(0)) is None
    assert main_choice([*work[:2], work[0]], ranked, lambda _: 0, policy, at(0)) is None
    assert main_choice([work[0], work[0], *work[1:]], ranked, lambda _: 0, policy, at(0)) == work[2]
    bad = replace(ranked[work[1]].candidate.snapshot, prior_session_range=None)
    assert not any(main_inputs(bad, "short").values())
    ranked[work[1]] = ProfiledCandidate(RankedCandidate(bad, .5), work[1][1])
    assert main_choice(work, ranked, lambda _: 0, policy, at(0)) is None
    options = [(p.score, p) for p in fallbacks("long")]
    assert fallback_choice(options[:2], config("fallback", 1), at(90)) is None
    options[2] = (.99, replace(options[2][1], strategy="participation"))
    assert fallback_choice(options, config("fallback", 1), at(90)) is None


def monitor(tmp_path, tier, arm):
    broker = PaperBroker(10_000)
    broker.get_buying_power = lambda: broker.cash
    clock = lambda: at(0 if tier == "main" else 15)
    for symbol in ("AA", "BB", "CC", "DD"):
        broker.process_quote(book(clock(), symbol=symbol))
    return MonitorLoop(broker, config(tier, arm), now_provider=clock,
                       performance_store=EquityPerformanceStore(tmp_path/"ledger.json", "test"))


def test_switch_still_requires_confirmation_and_preserves_pending_priority(tmp_path, monkeypatch):
    loop = monitor(tmp_path, "main", 4)
    ranked = opening("long")
    monkeypatch.setattr(loop, "_ranked_profiles", lambda _: list(ranked.values()))
    checked = []

    def confirm(symbol, *args, **kwargs):
        checked.append(symbol)
        return symbol == "AA"

    monkeypatch.setattr(loop, "_passes_confirmation", confirm)
    monkeypatch.setattr(loop, "_direction_still_valid", lambda *args: True)
    batch = [v.candidate.snapshot for v in ranked.values()]
    for _ in range(2):
        result, fallback = loop._select_candidate(batch, LoopSummary())
        assert result.candidate.snapshot.symbol == "AA" and not fallback
    assert checked == ["CC", "AA", "CC", "AA"]
    assert loop.ranking_decisions == [(at(0).date().isoformat(), "main", 4, "CC", "AA")]
    loop._confirmed_last_poll = {("AA", "bullish")}
    assert loop._select_candidate(batch, LoopSummary())[0].candidate.snapshot.symbol == "AA"
    assert checked[-2:] == ["AA", "AA"]


def test_fallback_uses_qualified_books_and_does_not_drop_mandatory_reserve(tmp_path):
    loop = monitor(tmp_path, "fallback", 4)
    picks = fallbacks("long")
    chosen, fallback = loop._select_session_fallback(picks, LoopSummary())
    assert chosen.candidate.snapshot.symbol == "CC" and fallback
    assert loop.ranking_decisions == [(at(0).date().isoformat(), "fallback", 4, "CC", "AA")]
    loop.broker.last_quotes.pop("CC")
    chosen, _ = loop._select_session_fallback(picks, LoopSummary())
    assert chosen.candidate.snapshot.symbol == "AA"
    loop._now = lambda: at(90)
    loop.broker.process_quote(book(at(90), symbol="DD"))
    reserve = replace(picks[0], strategy="participation", snapshot=snap(10, 90, "DD"))
    chosen, _ = loop._select_session_fallback([reserve], LoopSummary())
    assert chosen.candidate.snapshot.symbol == "DD"


@pytest.mark.parametrize("minute", [-2, 0])
def test_unexamined_primed_books_use_their_actual_observation_time(tmp_path, minute):
    loop = monitor(tmp_path, "main", 0)
    loop.recorder = SessionRecorder(tmp_path/"data")
    loop.confirmation = lambda _: SimpleNamespace(passed=True, signals_present=4, score=.9)
    loop._research_confirmations = {}
    base = at(minute)
    now = [base]
    loop._now = lambda: now[0]
    calls = []

    def fetch(symbol):
        calls.append(symbol)
        now[0] += timedelta(seconds=1)
        return book(now[0], symbol=symbol)

    loop.broker.get_execution_quote = fetch
    with loop._record_selection():
        loop._prime_research_confirmations([(s, "momentum") for s in ("AA", "BB", "CC")])
        now[0] += timedelta(seconds=2)
        loop._stage_quote("AA", "rank", loop._cohort_quotes["AA"])
        loop._record_primed_rank("DD", book(now[0] + timedelta(seconds=1), symbol="DD"), now[0])
    assert calls == ["AA", "BB", "CC"]
    raw = json.loads(next((tmp_path/"data").glob("*.jsonl")).read_text().splitlines()[-1])
    stages = raw["decision_trace"]["stages"]
    assert [(row["symbol"], row["time"]) for row in stages] == [
        ("BB", (base + timedelta(seconds=2)).isoformat()), ("CC", (base + timedelta(seconds=3)).isoformat()),
        ("AA", now[0].isoformat())]
    trace = DecisionTrace(raw["decision_trace"], now[0], base)
    assert not trace.gaps
