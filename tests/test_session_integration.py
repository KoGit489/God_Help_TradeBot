"""Paper-session handoff, execution safety and evidence across the two tiers."""
from datetime import timedelta
from decimal import Decimal

import pytest
from test_exits import assert_bracketed, legs
from test_fallback import at, snap
from god_help_tradebot.config import BotConfig, regular_session_strategy
from god_help_tradebot.monitor import MonitorLoop
from god_help_tradebot.paper import OrderSide, PaperBroker, Quote
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.recorded_history import decision_timeline
from god_help_tradebot.state import EquityPerformanceStore


def simulation(directory, cash=10_000):
    state = {"time": at(0), "rows": []}
    broker = PaperBroker(cash)
    broker.get_buying_power = lambda: broker.cash
    config = regular_session_strategy(BotConfig(position_pct_of_account=.05, allow_fallback=False))
    ledger = EquityPerformanceStore(directory / "ledger.json", "paper")
    loop = MonitorLoop(broker, config, performance_store=ledger, now_provider=lambda: state["time"],
                       snapshot_provider=lambda: state["rows"], allow_entries=True,
                       recorder=SessionRecorder(directory / "data"))
    assert config.position_pct_of_account == 1 and config.full_account_allocation
    return loop, broker, ledger, state


def book(moment, price=10, symbol="ABC", size=100_000):
    return Quote(symbol, *[Decimal(str(price))] * 3, Decimal(size), Decimal(size), asof=moment)


@pytest.mark.parametrize("sign,side", [(1, OrderSide.BUY), (-1, OrderSide.SHORT)])
def test_live_observation_and_continuation_handoff_with_recorded_rosters(tmp_path, sign, side):
    import json
    loop, broker, ledger, state = simulation(tmp_path)
    for minute, move in ((13, .01), (14, .08), (15, .18)):
        price = 10 + sign * move
        state.update(time=at(minute), rows=[snap(price, minute)])
        broker.process_quote(book(at(minute), price))
        result = loop.run_once()
        if minute < 15:
            assert not result.entries
    entry, = result.entries
    row = ledger.data["orders"][ledger.key(entry)]
    assert entry.side is side and row["fallback"] and row["entry_profile"].startswith("fallback_continuation_")
    assert Decimal(ledger.data["allocation"]["budget"]) == 10_000
    recording, = (tmp_path / "data").glob("*.jsonl")
    steps = list(decision_timeline([json.loads(line) for line in recording.read_text().splitlines()]))
    assert [s["time"] for s in steps if s["snapshots"]] == [at(m).isoformat() for m in (13, 14, 15)]


def test_mandatory_retry_rejects_stale_book_deploys_residual_and_never_reenters(tmp_path):
    loop, broker, ledger, state = simulation(tmp_path)
    state.update(time=at(89), rows=[snap(10, 89, volume=800)])
    broker.process_quote(book(at(89)))
    assert not loop.run_once().entries
    state.update(time=at(90))
    assert not loop.run_once().entries  # the observed book is a minute old
    state["time"] += timedelta(seconds=1)
    broker.process_quote(book(state["time"]))
    entry, = loop.run_once().entries
    assert entry.side is OrderSide.BUY and entry.quantity == 980
    for _ in range(4):
        state["time"] += timedelta(seconds=3)
        broker.process_quote(book(state["time"]))
        loop.run_once()
        assert_bracketed(loop, broker, "ABC")
    assert broker.get_position("ABC").quantity == 999  # last $10 is below the broker's buffered minimum
    assert ledger.data["allocation"] is None
    assert {leg.limit_price for leg in legs(loop, "ABC")[0]} == {Decimal("10.40")}
    state["time"] += timedelta(seconds=3)
    broker.process_quote(book(state["time"], 10.30))
    assert not loop.run_once().exits and not ledger.data["trades"]
    for _ in range(4):
        state["time"] += timedelta(seconds=3)
        broker.process_quote(book(state["time"], 10.4))
        assert not loop.run_once().entries
    trade, = ledger.data["trades"]
    assert trade["entry_profile"] == "fallback_participation_long"
    assert trade["exit_trigger"] == "take_profit_order"
    assert not ledger.data["active"] and not ledger.data["orders"]


def test_short_borrow_refusal_does_not_starve_mandatory_long(tmp_path):
    loop, broker, ledger, state = simulation(tmp_path)
    state.update(time=at(90), rows=[snap(9, 90, "AAA"), snap(10, 90, "BBB", volume=100)])
    broker.process_quote(book(at(90), 9, "AAA"))
    broker.process_quote(book(at(90), 10, "BBB"))
    submit = broker.submit_order
    attempted = []

    def reject(symbol, side, *args, **kwargs):
        attempted.append((symbol, side))
        if side is OrderSide.SHORT:
            raise RuntimeError("HTTP Status: 417, Code: OPENAPI_NO_BORROW")
        return submit(symbol, side, *args, **kwargs)

    broker.submit_order = reject
    order, = loop.run_once().entries
    assert attempted == [("AAA", OrderSide.SHORT), ("BBB", OrderSide.BUY)]
    assert order.symbol == "BBB" and ledger.data["orders"][ledger.key(order)]["fallback"]


def test_main_order_cannot_resume_inside_fallback_window(tmp_path):
    loop, _, _, state = simulation(tmp_path)
    state.update(time=at(90))
    assert loop._entry_order_open("AAA", OrderSide.BUY, fallback=True)
    assert not loop._entry_order_open("AAA", OrderSide.BUY, fallback=False)
    state.update(time=at(209))  # early closing minute
    assert not loop._entry_order_open("AAA", OrderSide.SHORT, fallback=True)
