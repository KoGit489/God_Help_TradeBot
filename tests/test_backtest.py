import hashlib
import json
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
import recorded_days as rd

from god_help_tradebot import BotConfig
from god_help_tradebot.backtest import ExecutionStress, ResearchBroker, _ReplayBroker, load_timeline, run_backtest
from god_help_tradebot.schedule import EASTERN


def _snap(symbol, price, day_low, day_high):
    return {
        "symbol": symbol, "price": price, "change_percent": 5.0,
        "volume": 500_000, "average_volume": 100_000,
        "bid": price - 0.01, "ask": price + 0.01,
        "day_low": day_low, "day_high": day_high,
    }


def _quote(symbol, bid, ask, last):
    return {"symbol": symbol, "bid": bid, "ask": ask, "last": last}


def _timeline_winning_long() -> list[dict]:
    # Patient limit rests at 2.995 (bid + 25% of spread); the rally never comes
    # back to it, so after 2 polls the loop chases at market (fills at 3.01),
    # then price rallies past the 3.90 target (30% above the 3.00 decision).
    return [
        {"time": "2026-10-07T10:00:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:05:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:10:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        # Chase market order fills on this step's quote.
        {"time": "2026-10-07T10:15:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:20:00-04:00",
         "snapshots": [_snap("GOW", 3.50, 2.80, 3.60)],
         "quotes": [_quote("GOW", 3.49, 3.51, 3.50)]},
        {"time": "2026-10-07T10:25:00-04:00",
         "snapshots": [_snap("GOW", 3.95, 2.80, 4.00)],
         "quotes": [_quote("GOW", 3.95, 3.96, 3.95)]},
        # Final step fills the take-profit order placed in the previous step.
        {"time": "2026-10-07T10:30:00-04:00",
         "snapshots": [_snap("GOW", 3.95, 2.80, 4.00)],
         "quotes": [_quote("GOW", 3.95, 3.96, 3.95)]},
    ]


def _timeline_losing_long() -> list[dict]:
    # The dip at 10:05 drops INTO the patient limit: filled at 2.76, bracket
    # re-anchors (stop 2.484). Price slides through it and the stop exits.
    return [
        {"time": "2026-10-07T10:00:00-04:00",
         "snapshots": [_snap("GOW", 3.00, 2.80, 3.20)],
         "quotes": [_quote("GOW", 2.99, 3.01, 3.00)]},
        {"time": "2026-10-07T10:05:00-04:00",
         "snapshots": [_snap("GOW", 2.75, 2.70, 3.20)],
         "quotes": [_quote("GOW", 2.75, 2.76, 2.75)]},
        {"time": "2026-10-07T10:10:00-04:00",
         "snapshots": [_snap("GOW", 2.60, 2.50, 3.20)],
         "quotes": [_quote("GOW", 2.60, 2.61, 2.60)]},
        {"time": "2026-10-07T10:15:00-04:00",
         "snapshots": [_snap("GOW", 2.45, 2.40, 3.20)],
         "quotes": [_quote("GOW", 2.45, 2.46, 2.45)]},
        # Final step fills the stop-exit order placed in the previous step.
        {"time": "2026-10-07T10:20:00-04:00",
         "snapshots": [_snap("GOW", 2.45, 2.40, 3.20)],
         "quotes": [_quote("GOW", 2.45, 2.46, 2.45)]},
    ]


def test_backtest_reports_a_winning_long_trade() -> None:
    result = run_backtest(_timeline_winning_long(), BotConfig(allow_fallback=False))

    assert result.total_trades == 1
    assert result.wins == 1
    assert result.losses == 0
    assert result.win_rate == 1.0
    assert result.realized_pnl > 0
    assert result.trades[0].side == "long"


def test_observed_replay_enters_later_fallback_after_untradeable_open(tmp_path):
    from god_help_tradebot.backtest import ExecutionStress, run_research_backtest
    from peak_scenarios import legacy_peak_config

    def step(time, bid, ask, change=None):
        stamp = f"2026-12-07T{time}-05:00"
        row = {"time": stamp, "quotes": [{**_quote("LATE", bid, ask, (bid + ask) / 2),
                                          "bid_volume": 100, "ask_volume": 100, "asof": stamp}]}
        if change is not None:
            row["snapshots"] = [{**_snap("LATE", 10, 9.9, 11), "change_percent": change}]
        return row

    tape = [step("09:30:00", 9, 11, -1), step("10:15:00", 9.99, 10, -10),
            step("10:15:05", 10.01, 10.02), step("15:59:00", 10, 10.01), step("15:59:05", 10, 10.01)]
    result = run_research_backtest(tape, legacy_peak_config(), tmp_path, ExecutionStress(slippage_bps=0, fee_per_share=0),
                                   starting_cash=10.03)
    trade, = json.loads((tmp_path / "execution.json").read_text())["trades"]
    assert trade["fallback"] and trade["direction"] == "long" and trade["research_intent"] == tape[1]["time"]
    assert trade["entry_quantity"] == 1 and Decimal(trade["entry_notional"]) == Decimal("10.02")
    assert trade["last_exit_fill_at"] == tape[-1]["time"]
    assert not result["errors"] and not result["missing_signals"] and not result["open_exposure"]
    assert result["entry_limits"]["fallback"] == {"submitted": 1, "any_fill": 1, "fully_filled": 1}
    assert result["entry_limits"]["main"]["submitted"] == 0
    pending = run_research_backtest(tape[:2], legacy_peak_config(), tmp_path / "before_fill", starting_cash=10.03)
    assert pending["entry_limits"]["fallback"] == {"submitted": 1, "any_fill": 0, "fully_filled": 0}


def test_more_idle_replay_polls_do_not_cause_more_ledger_writes(tmp_path, monkeypatch):
    from god_help_tradebot.backtest import run_research_backtest
    from god_help_tradebot.state import EquityPerformanceStore

    writes = []
    save = EquityPerformanceStore.save

    def counted(store):
        writes.append(store.path.parent.name)
        save(store)

    monkeypatch.setattr(EquityPerformanceStore, "save", counted)
    tape = [{"time": f"2026-12-07T10:00:{second:02d}-05:00"} for second in range(60)]
    for label, timeline in (("short", tape[:1]), ("long", tape)):
        result = run_research_backtest(timeline, BotConfig(), tmp_path / label)
        assert not result["trades"] and not result["errors"] and (tmp_path / label / "execution.json").exists()
    assert writes.count("short") == writes.count("long")


def test_backtest_reports_a_losing_long_trade() -> None:
    result = run_backtest(_timeline_losing_long(), BotConfig(allow_fallback=False))

    assert result.total_trades == 1
    assert result.losses == 1
    assert result.realized_pnl < 0


def test_backtest_no_trades_when_nothing_qualifies(tmp_path) -> None:
    empty = tmp_path / "t.json"
    empty.write_text('{"steps": []}', encoding="utf-8")

    result = run_backtest(load_timeline(empty), BotConfig(allow_fallback=False))

    assert result.total_trades == 0
    assert result.win_rate == 0.0


def test_full_allocation_backtest_counts_chunks_as_one_trade(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    timeline = []
    # The scan arms at 09:25 and the order goes out at the 09:30 open.
    for index, price in enumerate((3,) * 8 + (4, 3.95, 3.90, 3.90, 3.90)):
        stamp = f"2026-10-07T09:{25 + index:02d}:00-04:00"
        timeline.append({"time": stamp, "quotes": [{**_quote("GOW", price, price, price),
                                                    "ask_volume": 1000, "bid_volume": 1000, "asof": stamp}],
                         "snapshots": [_snap("GOW", 3, 2.8, 3.2)] if index < 8 else []})
        timeline.append({"time": stamp, "confirmations": {"GOW": {side: {"passed": True, "score": .9, "signals_present": 3, "asof": stamp}
                                                                 for side in ("bullish", "bearish")}}})
    for second in (0, 5):
        stamp = f"2026-10-07T15:59:{second:02d}-04:00"
        timeline.append({"time": stamp, "quotes": [{**_quote("GOW", 3.90, 3.90, 3.90),
                                                    "ask_volume": 1000, "bid_volume": 1000, "asof": stamp}]})
    from peak_scenarios import legacy_peak_config
    result = run_backtest(timeline, legacy_peak_config(), starting_cash=300)
    assert result.total_trades == result.wins == 1
    # A 99-share limit at $3.02, filled at $3.00, plus the affordable one-share tail.
    assert result.trades[0].quantity == 100
    assert result.realized_pnl == Decimal("90.00")
    assert not result.open_exposure
    for step in timeline:
        for quote in step.get("quotes", []):
            del quote["ask_volume"]
    assert run_backtest(timeline, legacy_peak_config(), starting_cash=300).total_trades == 0
    assert not list(tmp_path.iterdir())


def _compacted(tmp_path, **options):
    """A synthetic session written the way SessionRecorder writes it, then compacted for replay."""
    from god_help_tradebot.recorded_history import compact_day

    day = rd.trading_days(1)[0]
    raw = rd.write_day(tmp_path / "raw", day, **options)
    meta = compact_day(raw, day, tmp_path / "compact")
    return day, raw, meta, tmp_path / "compact" / meta["compact"]


def _replay(path, directory, config=None, stress=None):
    from god_help_tradebot.backtest import run_research_backtest
    from god_help_tradebot.recorded_history import read_compact
    from peak_scenarios import legacy_peak_config

    return run_research_backtest(read_compact(path), legacy_peak_config(config), directory, stress, recorded=True)


def _clock(hour, minute, second):
    return datetime(2026, 12, 3, hour, minute, second, tzinfo=EASTERN)


@pytest.mark.parametrize("factory", [lambda: _ReplayBroker(1000), lambda: ResearchBroker(1000, ExecutionStress())],
                         ids=["replay", "research"])
def test_replay_brokers_serve_completed_minute_bars_with_volume_deltas(factory):
    from god_help_tradebot.peak import PeakBar

    broker = factory()
    assert broker.recent_minute_bars("TEST", _clock(9, 31, 0)) is None  # nothing observed yet
    for when, price, volume in (((9, 30, 5), 10.0, 1000), ((9, 30, 35), 10.2, 1500), ((9, 30, 50), 10.1, 1800),
                                ((9, 31, 10), 10.3, 2300), ((9, 31, 40), 10.4, 2600)):
        broker.observe_trade("test", _clock(*when), price, volume)
    first = int(_clock(9, 30, 0).timestamp() // 60)
    assert broker.recent_minute_bars("TEST", _clock(9, 30, 59)) is None  # the minute in progress is never served
    assert broker.recent_minute_bars("TEST", _clock(9, 31, 45)) == [PeakBar(first, 10.0, 10.2, 10.0, 10.1, 800.0)]
    assert broker.recent_minute_bars("TEST", _clock(9, 32, 0)) == [
        PeakBar(first, 10.0, 10.2, 10.0, 10.1, 800.0), PeakBar(first + 1, 10.3, 10.4, 10.3, 10.4, 800.0)]

    # A minute whose cumulative volume did not move had no trades and is not a bar.
    broker.observe_trade("TEST", _clock(9, 32, 10), 10.5, 2600)
    assert [bar.minute for bar in broker.recent_minute_bars("TEST", _clock(9, 34, 0))] == [first, first + 1]

    # Quote-only observations make price-only bars; real and missing volumes never mix in one read.
    for when, price in (((9, 30, 5), 5.0), ((9, 31, 5), 5.5)):
        broker.observe_trade("QUIET", _clock(*when), price)
    assert [(bar.open, bar.close, bar.volume) for bar in broker.recent_minute_bars("QUIET", _clock(9, 32, 0))] == [
        (5.0, 5.0, 0.0), (5.5, 5.5, 0.0)]
    broker.observe_trade("MIXED", _clock(9, 30, 5), 7.0, 100)
    broker.observe_trade("MIXED", _clock(9, 30, 40), 7.1, 150)
    broker.observe_trade("MIXED", _clock(9, 31, 20), 7.2)
    assert [bar.volume for bar in broker.recent_minute_bars("MIXED", _clock(9, 32, 0))] == [0.0, 0.0]

    # A lower cumulative volume is a feed reset: no delta (and never negative volume) for that observation.
    broker.observe_trade("RESET", _clock(9, 30, 5), 3.0, 900)
    broker.observe_trade("RESET", _clock(9, 30, 20), 3.1, 950)
    broker.observe_trade("RESET", _clock(9, 31, 5), 3.2, 10)
    broker.observe_trade("RESET", _clock(9, 31, 30), 3.3, 40)
    assert [bar.volume for bar in broker.recent_minute_bars("RESET", _clock(9, 32, 0))] == [50.0, 30.0]


def test_recorded_replay_runs_the_peak_detector_on_completed_minute_bars(tmp_path, monkeypatch):
    from god_help_tradebot.peak import PeakBar, PeakTracker

    day, raw, meta, path = _compacted(tmp_path)
    served, fed = [], []
    fetch, update = _ReplayBroker.recent_minute_bars, PeakTracker.update

    def watch_fetch(self, symbol, now):
        bars = fetch(self, symbol, now)
        served.append((now, bars))
        return bars

    def watch_update(self, **kwargs):
        fed.append(list(kwargs["bars"]))
        return update(self, **kwargs)

    monkeypatch.setattr(_ReplayBroker, "recent_minute_bars", watch_fetch)
    monkeypatch.setattr(PeakTracker, "update", watch_update)
    result = _replay(path, tmp_path / "run")
    assert result["trades"] == 1 and not result["errors"] and not result["open_exposure"]
    assert served and any(bars for _, bars in served) and any(fed)
    for now, bars in served:
        assert bars is None or all(isinstance(bar, PeakBar) and bar.minute < int(now.timestamp() // 60) for bar in bars)


@pytest.mark.parametrize("polls", [1, 2, 4])
def test_recorded_replay_exits_with_limit_orders_and_reprices_after_exit_chase_polls(tmp_path, monkeypatch, polls):
    from god_help_tradebot.paper import OrderSide, OrderType
    from god_help_tradebot.risk import exit_limit_price

    # The book falls through the first closing-minute limit, so the watchdog has to cancel and re-price it wider.
    closing = (("15:59:00", 12.6),) + tuple((f"15:59:{second:02d}", 11.5) for second in range(5, 35, 5))
    day, raw, meta, path = _compacted(tmp_path, closing=closing)
    submitted = []
    submit = ResearchBroker.submit_order

    def watch(self, symbol, side, quantity, order_type, **kwargs):
        quote = self.get_latest_quote(symbol)
        order = submit(self, symbol, side, quantity, order_type, **kwargs)
        submitted.append((self.now.strftime("%H:%M:%S"), side, order_type, order.limit_price, quote))
        return order

    monkeypatch.setattr(ResearchBroker, "submit_order", watch)
    result = _replay(path, tmp_path / "run", BotConfig(exit_chase_polls=polls))
    assert result["trades"] == 1 and not result["errors"] and not result["open_exposure"]
    assert not [item for item in submitted if item[2] is OrderType.MARKET]
    assert [item for item in submitted if item[1] is OrderSide.SELL and item[2] is OrderType.STOP]  # the 10% stop
    exits = [item for item in submitted if item[1] is OrderSide.SELL and item[2] is OrderType.LIMIT]
    assert [item[0] for item in exits] == ["15:59:00", f"15:59:{5 * polls:02d}"]
    for attempt, (_, _, _, limit, quote) in enumerate(exits):
        expected = exit_limit_price(quote.bid, quote.ask, quote.last, sell=True, forced=True, attempt=attempt)
        assert limit == expected
    assert exits[0][3] == Decimal("12.34") and exits[1][3] == Decimal("11.04")
    trade, = json.loads((tmp_path / "run" / "execution.json").read_text())["trades"]
    # The first limit never crossed the 11.50 book; the re-priced one filled at the touch, not at its limit.
    assert trade["exit_trigger"] == "closing_minute"
    assert trade["last_exit_fill_at"] == rd.at(day, f"15:59:{5 * polls + 5:02d}").isoformat()
    assert Decimal(trade["exit_average_price"]) == Decimal("11.5") * (1 - Decimal("0.0002"))


def test_a_rejected_closing_exit_is_settled_instead_of_left_as_open_exposure(tmp_path, monkeypatch):
    from god_help_tradebot.paper import OrderSide, OrderType

    day, raw, meta, path = _compacted(tmp_path)
    rejected = []
    submit = ResearchBroker.submit_order

    def watch(self, symbol, side, quantity, order_type, **kwargs):
        try:
            return submit(self, symbol, side, quantity, order_type, **kwargs)
        except RuntimeError as exc:
            if "modeled rejection" in str(exc):
                rejected.append((self.now.strftime("%H:%M:%S"), side, order_type))
            raise

    monkeypatch.setattr(ResearchBroker, "submit_order", watch)
    for every in range(2, 10):
        result = _replay(path, tmp_path / f"every{every}", stress=ExecutionStress(reject_every=every, partial_fraction=0.5))
        assert result["trades"] == 1 and not result["open_exposure"] and not result["errors"], every
    # Some of the sweep rejects the closing-minute exit itself, which has no later quote to be retried against.
    assert ("15:59:00", OrderSide.SELL, OrderType.LIMIT) in rejected


def test_compact_day_rebuilds_each_entry_attempt_as_one_executable_step(tmp_path):
    from god_help_tradebot.recorded_history import COMPACT_VERSION, read_compact

    day, raw, meta, path = _compacted(tmp_path)
    steps = list(read_compact(path))
    assert (meta["lines"], meta["steps"], meta["entry_steps"], meta["eligible"], meta["drops"], meta["placeholders"]) == (
        19, 13, 1, True, {}, 3)
    assert meta["hash"] == hashlib.sha256(raw.read_bytes()).hexdigest()
    assert meta["compact"] == f"{day.isoformat()}-{meta['hash'][:12]}-c{COMPACT_VERSION}.jsonl"
    entry = steps[2]  # the 09:30 attempt: snapshots, confirmations and the executable quote are one step
    assert entry["time"] == rd.at(day, "09:30:02").isoformat() and [row["symbol"] for row in entry["snapshots"]] == ["TEST"]
    assert entry["quotes"][0]["asof"] == entry["time"] and entry["confirmations"]["TEST"]["bullish"]["passed"] is True
    assert all(step["quotes"] and not step["snapshots"] for step in steps[3:])
    times = [datetime.fromisoformat(step["time"]) for step in steps]
    assert times == sorted(set(times))
    for step, when in zip(steps, times):
        assert all(bar[1] < int(when.timestamp() // 60) for bar in step["bars"])
    assert sum(len(step["bars"]) for step in steps) == meta["bars"] == 3


def test_capped_recording_inventory_is_rebuilt_for_uncapped_policy(tmp_path, monkeypatch):
    from dataclasses import replace
    from god_help_tradebot import recorded_history as history

    day = rd.trading_days(1)[0]
    data, root = tmp_path / "data", tmp_path / "research"
    rd.write_day(data, day, spread=1)
    strategy = history.regular_session_strategy
    with monkeypatch.context() as old:
        old.setattr(history, "COMPACT_VERSION", 4)
        old.setattr(history, "regular_session_strategy", lambda config: replace(strategy(config), spread_cap_enabled=True))
        store = history.RecordedStore(root, data)
        assert store.refresh(rd.after(day).date())["band_eligible_days"] == 0
    restored = history.RecordedStore(root, data)
    report = restored.refresh(rd.after(day).date())
    assert report["compacted_now"] == 1 and report["band_eligible_days"] == 1
    assert restored.refresh(rd.after(day).date())["compacted_now"] == 0


def test_compact_day_drops_bad_lines_instead_of_failing(tmp_path):
    from god_help_tradebot.recorded_history import compact_day, read_compact

    day = rd.trading_days(1)[0]
    clean = rd.raw_day_lines(day)
    book = rd.quote_row("TEST", 12.6, rd.at(day, "09:30:18"))
    junk = [
        "{not json", "[1, 2]", json.dumps({"time": "yesterday", "snapshots": [], "quotes": []}),
        json.dumps({"time": rd.at(date(2026, 12, 2), "10:00:00").isoformat(), "quotes": [book]}),
        json.dumps({"time": rd.at(day, "03:00:00").isoformat(), "quotes": [book]}),
        json.dumps({"time": rd.at(day, "09:30:17").isoformat(),
                    "quotes": [rd.quote_row("TEST", 12.6, rd.at(day, "09:29:00"))]}),
        json.dumps({"time": rd.at(day, "09:30:18").isoformat(), "quotes": [{**book, "bid": 12.7, "ask": 12.5}]}),
        json.dumps({"time": rd.at(day, "09:30:16").isoformat(), "quotes": [book]}),
        json.dumps({"time": rd.at(day, "09:30:19").isoformat(), "confirmations": {"TEST": {"bullish": {
            "score": 0.9, "passed": True, "signals_present": 3, "asof": rd.at(day, "10:30:00").isoformat()}}}}),
    ]
    encoded = [json.dumps(line) for line in clean]
    at_20 = next(index for index, line in enumerate(clean) if line["time"] == rd.at(day, "09:30:20").isoformat())
    lines = encoded[:at_20] + junk + [encoded[at_20], encoded[at_20]] + encoded[at_20 + 1:]
    dirty = tmp_path / "dirty" / f"{day.isoformat()}.jsonl"
    dirty.parent.mkdir()
    dirty.write_text("\n".join(lines) + "\n", encoding="utf-8")
    meta = compact_day(dirty, day, tmp_path / "compact")
    assert meta["steps"] == 13 and meta["eligible"] and meta["lines"] == len(lines)
    assert meta["drops"] == {"unparseable": 2, "bad_time": 1, "wrong_day": 1, "outside_session": 1, "stale_quote": 1,
                             "bad_quote": 1, "out_of_order": 1, "bad_confirmation": 1, "duplicate": 1}
    _, _, reference, reference_path = _compacted(tmp_path / "reference")
    assert list(read_compact(tmp_path / "compact" / meta["compact"])) == list(read_compact(reference_path))


def test_compact_day_marks_a_day_without_a_regular_session_entry_book_ineligible(tmp_path):
    from god_help_tradebot.recorded_history import compact_day

    day = rd.trading_days(1)[0]
    pre_open = rd.write_lines(tmp_path / "pre", day, rd.raw_day_lines(day)[:3])  # one executable book, before the open
    meta = compact_day(pre_open, day, tmp_path / "compact")
    assert (meta["steps"], meta["entry_steps"], meta["eligible"], meta["drops"]) == (1, 0, False, {})

    stale = []
    for line in rd.raw_day_lines(day):
        age = timedelta(seconds=60)
        quotes = [{**quote, "asof": (datetime.fromisoformat(line["time"]) - age).isoformat()} if quote["asof"] else quote
                  for quote in line.get("quotes", [])]
        stale.append({**line, "quotes": quotes} if "quotes" in line else line)
    meta = compact_day(rd.write_lines(tmp_path / "stale", day, stale), day, tmp_path / "compact")
    assert (meta["steps"], meta["eligible"], meta["drops"]) == (0, False, {"stale_quote": 13})


@pytest.mark.parametrize("signals", [False, True], ids=["no_selection_signals", "m5_selection_signals"])
def test_compact_day_accepts_a_session_written_by_the_real_monitor_and_recorder(tmp_path, signals):
    """The other fixtures are hand-built lines; this day is written by MonitorLoop and SessionRecorder themselves."""
    from types import SimpleNamespace

    from god_help_tradebot import MonitorLoop, PaperBroker
    from god_help_tradebot.paper import Quote
    from god_help_tradebot.recorded_history import compact_day, read_compact
    from god_help_tradebot.recorder import SessionRecorder
    from god_help_tradebot.screen import MarketSnapshot
    from god_help_tradebot.selection_signals import SELECTION_RULES, window
    from god_help_tradebot.topmovers import MOVER_RANK_RULES
    from god_help_tradebot.backtest import _snapshot_from

    day = rd.trading_days(1)[0]
    clock = [rd.at(day, "09:00:00")]
    loop = MonitorLoop(PaperBroker(1000), now_provider=lambda: clock[0], recorder=SessionRecorder(tmp_path / "raw"))

    def candidate():
        values = dict(selection_history_days=4, selection_asof=window(clock[0])[1].isoformat(),
                      same_time_relative_volume=3.1, market_relative_strength=1.2) if signals else {}
        return MarketSnapshot("TEST", 10.0, 3.0, 300_000, 100_000, 9.99, 10.01, 9.0, 11.0, open_price=9.8,
                              previous_close=9.7, gainer_rank=2, mover_rank_rules=MOVER_RANK_RULES,
                              selection_rules=SELECTION_RULES, **values)

    def book(price):
        return Quote("TEST", Decimal(str(price - 0.01)), Decimal(str(price + 0.01)), Decimal(str(price)),
                     Decimal("100000"), Decimal("100000"), asof=clock[0])

    for stamp in ("09:00:00", "09:29:55"):  # pre-open scans: the pick is armed but no order may be placed yet
        clock[0] = rd.at(day, stamp)
        loop._record([candidate()])
    clock[0] = rd.at(day, "09:30:00") + timedelta(milliseconds=350)  # the open: scan, confirmation, then the entry book
    loop._record([candidate()])
    clock[0] += timedelta(milliseconds=900)
    loop.recorder.record_confirmation(clock[0], "TEST", "bullish", SimpleNamespace(score=0.9, passed=True, signals_present=3))
    clock[0] += timedelta(milliseconds=600)
    loop._record_quotes([book(10.0)])
    for minute, price in enumerate((10.2, 10.6, 11.0), start=1):  # one quote-only line per held poll
        clock[0] = rd.at(day, "09:30:00") + timedelta(minutes=minute)
        loop._record_quotes([book(price)])

    meta = compact_day(next((tmp_path / "raw").glob("*.jsonl")), day, tmp_path / "compact")
    assert (meta["eligible"], meta["entry_steps"], meta["drops"], meta["placeholders"]) == (True, 1, {}, 3)
    steps = list(read_compact(tmp_path / "compact" / meta["compact"]))
    entry = steps[0]
    assert [row["symbol"] for row in entry["snapshots"]] == ["TEST"]
    row, = entry["snapshots"]
    assert _snapshot_from(row, when=datetime.fromisoformat(entry["time"])).gainer_rank == 2
    assert _snapshot_from({**row, "mover_rank_rules": None}).gainer_rank is None
    with pytest.raises(ValueError, match="invalid observed mover rank"):
        _snapshot_from({**row, "gainer_rank": True})
    assert entry["confirmations"]["TEST"]["bullish"]["passed"] is True and entry["quotes"][0]["asof"] == entry["time"]
    assert [bool(step["snapshots"]) for step in steps] == [True, False, False, False]


def test_recorded_store_compacts_completed_trading_days_once_and_notices_changed_files(tmp_path):
    from god_help_tradebot.recorded_history import RecordedStore

    days = rd.trading_days(3)
    data = tmp_path / "data"
    for day in days:
        rd.write_day(data, day)
    rd.write_day(data, date(2026, 12, 5))  # a Saturday is not a trading day
    (data / "notes.jsonl").write_text("{}", encoding="utf-8")
    store = RecordedStore(tmp_path / "research", data)
    report = store.refresh(days[2])  # the newest file belongs to the day still in progress
    assert (report["completed_days"], report["compacted_now"], report["eligible_days"]) == (2, 2, 2)
    assert report["partial_days"] == [days[2].isoformat(), "2026-12-05"]
    assert [item["day"] for item in store.days()] == [day.isoformat() for day in days[:2]]
    report = store.refresh(rd.after(days[2]).date())
    assert (report["completed_days"], report["compacted_now"], report["pending_compaction"]) == (3, 1, [])
    fingerprints = {item["day"]: item["fingerprint"] for item in store.days()}
    assert len(fingerprints) == 3 and all(len(value) == 16 for value in fingerprints.values())

    again = RecordedStore(tmp_path / "research", data)  # the index is persistent: nothing is compacted twice
    assert again.refresh(rd.after(days[2]).date())["compacted_now"] == 0
    assert {item["day"]: item["fingerprint"] for item in again.days()} == fingerprints
    assert sum(1 for _ in again.steps(days[0].isoformat())) == 13

    rd.write_day(data, days[1], price=11.0)  # a recorded day rewritten later is a different day
    report = again.refresh(rd.after(days[2]).date())
    changed = {item["day"]: item["fingerprint"] for item in again.days()}
    assert report["compacted_now"] == 1 and changed[days[1].isoformat()] != fingerprints[days[1].isoformat()]
    assert {key: value for key, value in changed.items() if key != days[1].isoformat()} == {
        key: value for key, value in fingerprints.items() if key != days[1].isoformat()}
    assert len(list((tmp_path / "research" / "recorded").glob("*.jsonl"))) == 3  # the stale copy was removed

    slow = RecordedStore(tmp_path / "slow", data)  # an exhausted time budget leaves the rest for the next run
    report = slow.refresh(rd.after(days[2]).date(), deadline=0.0, clock=lambda: 1.0)
    assert report["compacted_now"] == 0 and len(report["pending_compaction"]) == 3 and report["completed_days"] == 0


def test_replay_cache_is_keyed_by_inputs_and_forgets_other_rules(tmp_path):
    from god_help_tradebot.recorded_history import ReplayCache

    path = tmp_path / "replay-cache.jsonl"
    cache = ReplayCache(path, "rules-a")
    key = cache.key("2026-12-01", "fingerprint", {"entry_chase_polls": 2}, None)
    assert cache.get(key) is None and key != cache.key("2026-12-01", "fingerprint", {"entry_chase_polls": 1}, None)
    cache.put(key, "2026-12-01", {"trades": 1})
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"k": "torn')  # an interrupted write must not poison the file
    assert ReplayCache(path, "rules-a").get(key) == {"trades": 1}
    other = ReplayCache(path, "rules-b")
    assert other.get(key) is None
    other.put("later", "2026-12-02", {"trades": 2})
    assert [json.loads(line)["v"] for line in path.read_text().splitlines()] == ["rules-b"]
    other.rewrite({"2026-12-09"})
    assert ReplayCache(path, "rules-b").items == {}


def test_combine_days_aggregates_per_day_replays():
    from god_help_tradebot.recorded_history import combine_days

    first = {"trades": 2, "net_pnl": 30.0, "wins": 1, "exit_attempts": 2, "on_time_exits": 2, "drawdown": 0.03,
             "loss_severity": 0.01, "trade_returns": [0.02, -0.01], "traded_notional": 200.0,
             "trade_keys": ["T:long:1", "T:long:2"], "open_exposure": False, "win_rate": 0.5}
    second = {"trades": 1, "net_pnl": -5.0, "wins": 0, "exit_attempts": 1, "on_time_exits": 0, "drawdown": 0.05,
              "loss_severity": 0.02, "trade_returns": [-0.05], "traded_notional": 100.0, "trade_keys": ["T:long:1"],
              "open_exposure": False, "win_rate": 0.0}
    total = combine_days([("2026-12-01", first), ("2026-12-02", second)])
    assert (total["trades"], total["net_pnl"], total["wins"], total["traded_notional"]) == (3, 25.0, 1, 300.0)
    assert total["win_rate"] == pytest.approx(1 / 3) and total["on_time_exit_rate"] == pytest.approx(2 / 3)
    assert (total["drawdown"], total["loss_severity"]) == (0.05, 0.02)
    assert total["closed_drawdown"] == pytest.approx(1 - 0.99 * 0.95)  # the peak is after the first +2% trade
    assert total["trade_keys"] == ["2026-12-01:T:long:1", "2026-12-01:T:long:2", "2026-12-02:T:long:1"]
    assert total["by_day"] == {"2026-12-01": {"net_pnl": 30.0, "trades": 2}, "2026-12-02": {"net_pnl": -5.0, "trades": 1}}
    assert total["open_exposure"] is False
    assert combine_days([("2026-12-01", first), ("2026-12-02", {**second, "open_exposure": True})])["open_exposure"]


def test_plan_window_takes_the_holdout_from_the_newest_unused_days():
    from god_help_tradebot.recorded_history import plan_window

    quotas = {"training": 4, "validation": 2, "holdout": 2}
    days = [(f"2026-11-{number:02d}", 1) for number in range(1, 16)]
    plan = plan_window(days, quotas)
    assert plan["ok"] and plan["holdout"] == ["2026-11-14", "2026-11-15"]
    assert plan["folds"] == [["2026-11-08", "2026-11-09"], ["2026-11-10", "2026-11-11"], ["2026-11-12", "2026-11-13"]]
    assert plan["training"] == [f"2026-11-{number:02d}" for number in range(1, 8)]
    used = plan["holdout"] + sum(plan["folds"], []) + plan["training"]
    assert len(used) == len(set(used)) == 15  # the groups never share a day

    reused = plan_window(days, quotas, after="2026-11-14")  # the previous holdout ended on the 14th
    assert not reused["ok"] and reused["holdout"] == [] and reused["missing_trades"] == 1
    assert "after the previous holdout" in reused["reason"] and "2026-11-14" in reused["reason"]
    assert plan_window(days, quotas, after="2026-11-13")["holdout"] == ["2026-11-14", "2026-11-15"]

    short = plan_window(days[:9], quotas)
    assert not short["ok"] and "training needs 4" in short["reason"] and short["missing_trades"] == 3
    folds = plan_window(days[:7], quotas)
    assert not folds["ok"] and "walk-forward fold 1" in folds["reason"] and folds["folds"] == []
    assert folds["missing_trades"] == 5
    assert not plan_window(days[:12], {**quotas, "training": 9})["ok"]
    assert plan_window([("2026-11-01", 5), ("2026-11-02", 5), ("2026-11-03", 5)], {"training": 1, "validation": 1,
                                                                                    "holdout": 1}, folds=1)["ok"]


def test_paired_bootstrap_is_deterministic_and_reports_a_lower_bound():
    from god_help_tradebot.recorded_history import paired_bootstrap

    gains = [5.0, 3.0, 4.0, 6.0, 2.0, 5.0, 4.0, 3.0, 5.0, 4.0]
    first = paired_bootstrap(gains, "seed")
    assert first == paired_bootstrap(gains, "seed") and first["n"] == 10 and first["resamples"] == 2000
    assert 0 < first["lower"] <= first["mean"] <= first["upper"]
    noisy = paired_bootstrap([10, -9, 8, -10, 9, -8, 7, -9, 8, -9], "seed")
    assert noisy["lower"] < 0 < noisy["upper"]
    assert paired_bootstrap([], "seed")["n"] == 0


def test_live_peak_bars_context_and_news_survive_recording_and_compaction(tmp_path):
    from types import SimpleNamespace
    from test_daily_peak import _PeakRun, momentum, _NewsStub
    from god_help_tradebot.peak import NewsSignal
    from god_help_tradebot.recorder import SessionRecorder, load_recorded_day
    from god_help_tradebot.recorded_history import compact_day, read_compact
    from god_help_tradebot.peakstudies import clean_peak_input
    from god_help_tradebot.backtest import ResearchBroker, ExecutionStress

    live = _PeakRun(tmp_path, momentum, news=_NewsStub(NewsSignal(0.5, 0.8)))
    def snapshot(symbol, now, price, *, bars, quote):
        assert symbol == quote.symbol == "TEST" and bars == live.bars
        return {"peer_divergence": {"asof": now.timestamp(), "values": [0.8, -0.3]}}
    live.loop.peak_context = SimpleNamespace(snapshot=snapshot)
    live.loop.recorder = SessionRecorder(tmp_path / "data")
    live.poll()
    live.poll()
    source, = (tmp_path / "data").glob("*.jsonl")
    raw = load_recorded_day(source)
    recorded = [row["peak_inputs"]["TEST"] for row in raw if "peak_inputs" in row]
    assert len(recorded) == 2 and "bars" in recorded[0] and "bars" not in recorded[1]
    assert recorded[0]["bars"][-1][-1] > 0
    assert recorded[0]["news"] == {"direction": "long", "pressure": 0.5, "freshness": 0.8}
    meta = compact_day(source, live.clock.date(), tmp_path / "compact")
    assert meta["peak_steps"] == 2 and not meta["drops"]
    assert meta["peak_source_polls"] == {"peer_divergence": 2}
    replay = ResearchBroker(1000, ExecutionStress())
    for step in read_compact(tmp_path / "compact" / meta["compact"]):
        replay.now = datetime.fromisoformat(step["time"])
        for symbol, raw_peak in step.get("peak_inputs", {}).items():
            clean = clean_peak_input(raw_peak, replay.now.timestamp())
            assert clean is not None
            replay.peak_inputs[symbol] = {**replay.peak_inputs.get(symbol, {}), **clean}
    assert replay.recent_minute_bars("TEST", replay.now) == live.bars
    assert replay.peak_inputs["TEST"]["news"] == recorded[0]["news"]
    assert replay.peak_inputs["TEST"]["context"] == recorded[-1]["context"]


def test_cli_merge_preserves_bars_and_rejects_conflicting_or_unfinished_observations():
    from god_help_tradebot.backtest import merge_observations
    from god_help_tradebot.peakstudies import STUDY_RULES

    now = _clock(10, 0, 0)
    minute = int(now.timestamp() // 60)
    row = ["TEST", minute - 1, 100, 102, 99, 101, None]
    evidence = {"rules": STUDY_RULES, "asof": now.timestamp(), "context": {},
                "news": {"direction": "long", "pressure": -.4, "freshness": 1}}
    first = {"time": now.isoformat(), "bars": [row], "peak_inputs": {"TEST": evidence}}
    merged, = merge_observations([first, first])
    assert merged["bars"] == [row] and merged["peak_inputs"]["TEST"] == evidence
    for bad in ([*row[:5], 100, None], [row[0], minute, *row[2:]]):
        with pytest.raises(ValueError, match="compact minute bar"):
            merge_observations([first, {**first, "bars": [bad]}])
    with pytest.raises(ValueError, match="conflicting peak"):
        merge_observations([first, {**first, "peak_inputs": {"TEST": {**evidence, "asof": now.timestamp() - 1}}}])


def test_compaction_does_not_attach_later_peak_inputs_to_a_pending_earlier_step(tmp_path):
    from god_help_tradebot.recorded_history import compact_day, read_compact
    from god_help_tradebot.peakstudies import STUDY_RULES, clean_peak_input

    day = date(2026, 12, 9)
    first, later = rd.at(day, "10:00:00"), rd.at(day, "10:03:00")
    evidence = {"rules": STUDY_RULES, "asof": later.timestamp(), "context": {},
                "news": {"direction": "long", "pressure": 0.2, "freshness": 1},
                "bars": [[int(later.timestamp() // 60) - 1, 10, 11, 9, 10, 500]]}
    lines = [
        {"time": first.isoformat(), "snapshots": [rd.snapshot_row("TEST", 10, 300000)],
         "quotes": [rd.quote_row("TEST", 10, first)]},
        {"time": later.isoformat(), "quotes": [rd.quote_row("TEST", 10, later)],
         "peak_inputs": {"TEST": evidence}},
    ]
    source = rd.write_lines(tmp_path / "raw", day, lines)
    meta = compact_day(source, day, tmp_path / "compact")
    steps = list(read_compact(tmp_path / "compact" / meta["compact"]))
    assert len(steps) == 2 and "peak_inputs" not in steps[0]
    assert clean_peak_input(steps[1]["peak_inputs"]["TEST"], later.timestamp()) == evidence

    # A withheld (non-executable) quote must not carry its old context into a later executable poll.
    lines[0]["peak_inputs"] = {"TEST": {**evidence, "bars": [], "asof": first.timestamp()}}
    lines[0]["quotes"] = []
    del lines[1]["peak_inputs"]
    source = rd.write_lines(tmp_path / "stale", day, lines)
    meta = compact_day(source, day, tmp_path / "compact")
    assert meta["drops"]["stale_peak_input"] == 1 and meta["peak_steps"] == 0
    assert all("peak_inputs" not in step for step in read_compact(tmp_path / "compact" / meta["compact"]))


@pytest.mark.parametrize("age, expected", [(0, 0.7), (91, 0)])
def test_monitor_replay_never_refreshes_stale_news(tmp_path, age, expected):
    from test_daily_peak import _PeakRun, momentum

    live = _PeakRun(tmp_path, momentum)
    live.broker.peak_inputs = {"TEST": {"asof": (live.clock + timedelta(seconds=5)).timestamp() - age,
                                      "news": {"direction": "long", "pressure": 0.7, "freshness": 1}}}
    live.poll()
    assert live.loop._peak_inputs["TEST"]["news"]["pressure"] == expected


def test_standalone_replay_uses_private_temp_outside_the_checkout(tmp_path, monkeypatch):
    import tempfile
    from pathlib import Path
    from god_help_tradebot import backtest

    isolated = tmp_path / "scratch"
    isolated.mkdir()
    used = []
    monkeypatch.setattr(tempfile, "tempdir", str(isolated))

    def check_directory(*args, **kwargs):
        temp = tempfile.TemporaryDirectory(*args, **kwargs)
        used.append(Path(temp.name))
        return temp

    monkeypatch.setattr(backtest, "TemporaryDirectory", check_directory)
    report = run_backtest(_timeline_winning_long(), BotConfig(allow_fallback=False))
    assert report.wins == 1
    assert len(used) == 1 and used[0].parent == isolated and not used[0].exists()
