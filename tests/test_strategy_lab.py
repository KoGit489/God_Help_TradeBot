"""The strategy lab: replay math, five-minute peak simulation, publication gates and the files the bot reads."""

import json
import shutil
from array import array
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from god_help_tradebot import BotConfig
from god_help_tradebot import strategy_lab as lab
from god_help_tradebot.config import regular_session_strategy
from god_help_tradebot.research import lab_parameters
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot

FLAT = lab.Scenario("flat", "no slippage", slippage=0.0)
SCENARIO = {scenario.name: scenario for scenario in lab.SCENARIOS}
SYMBOLS = 10
M5_DAYS = 60


# --- Synthetic archives --------------------------------------------------------------------------


def weekdays(end: date, count: int) -> list[date]:
    days, cursor = [], end
    while len(days) < count:
        if cursor.weekday() < 5:
            days.append(cursor)
        cursor -= timedelta(days=1)
    return days[::-1]


def write_pages(root: Path, key: str, rows: list[dict], per_page: int = 1000) -> None:
    folder = root / "webull" / "bars" / key
    folder.mkdir(parents=True, exist_ok=True)
    for start in range(0, len(rows), per_page):
        page = rows[start:start + per_page]
        end_ms = int(datetime.fromisoformat(page[-1]["time"]).timestamp() * 1000)
        (folder / f"{end_ms}.json").write_text(json.dumps({"bars": page}), encoding="utf-8")


def daily_row(symbol: str, day: date, open_: float, high: float, low: float, close: float, volume: float) -> dict:
    return {"symbol": symbol, "timespan": "D", "time": f"{day.isoformat()}T00:00:00-05:00",
            "open": open_, "high": high, "low": low, "close": close, "volume": volume}


def build_daily(root: Path, last_day: date, sessions: int = 120) -> list[date]:
    """Ten symbols that gap up 3% every morning and fade back; each pops on 6x volume once every 11 sessions,
    so some days have a main pick and some only have the fallback."""
    days = weekdays(last_day, sessions)
    for number in range(SYMBOLS):
        symbol = f"G{number:02d}"
        price = 6.0 + number
        write_pages(root, f"{symbol}-D", [
            daily_row(symbol, day, price * 1.03, price * 1.04, price * 0.99, price,
                      6_000_000 if (index + number) % 11 == 0 else 1_000_000)
            for index, day in enumerate(days)], per_page=1200)
    return days


def staircase(start: float = 100.0) -> list[float]:
    """Closes of the 78 regular-session bars: flat, four climbs with shallow 1.1% pullbacks, one last climb,
    then a sharp 6% drop from the day's peak and flat to the close."""
    closes, price = [start] * 6, start
    for _ in range(4):
        for _ in range(3):
            price *= 1.04 ** (1 / 3)
            closes.append(price)
        for _ in range(2):
            price *= 0.989 ** (1 / 2)
            closes.append(price)
    for _ in range(3):
        price *= 1.04 ** (1 / 3)
        closes.append(price)
    for _ in range(4):
        price *= 0.94 ** (1 / 4)
        closes.append(price)
    return closes + [price] * (78 - len(closes))


def bars_from(closes: list[float]) -> list[tuple[float, float, float, float]]:
    """(open, high, low, close) bars with no wicks: each bar opens at the previous close."""
    previous, bars = closes[0], []
    for close in closes:
        bars.append((previous, max(previous, close), min(previous, close), close))
        previous = close
    return bars


def m5_rows(symbol: str, day: date, closes: list[float], stamp_shift: int = 0) -> list[dict]:
    """Two pre-market bars, the regular session (busiest at the open and the last bar) and a post-market bar.
    `stamp_shift=5` stamps every bar with its END instead of its start."""
    opening = datetime(day.year, day.month, day.day, 9, 30, tzinfo=EASTERN)
    rows = []

    def add(minutes: int, open_: float, close: float, volume: float) -> None:
        stamp = opening + timedelta(minutes=minutes + stamp_shift)
        rows.append({"symbol": symbol, "timespan": "M5", "time": stamp.isoformat(), "open": open_,
                     "high": max(open_, close), "low": min(open_, close), "close": close, "volume": volume})

    add(-10, closes[0], closes[0], 50_000)
    add(-5, closes[0], closes[0], 200_000)
    for index, (open_, _, _, close) in enumerate(bars_from(closes)):
        add(5 * index, open_, close, 800_000 if index == 0 else 500_000 if index == len(closes) - 1 else 100_000)
    add(390, closes[-1], closes[-1], 50_000)
    return rows


def build_m5(root: Path, days: list[date], shifts: list[int] | None = None) -> None:
    for number in range(SYMBOLS):
        rows = []
        for day in days:
            rows += m5_rows(f"G{number:02d}", day, staircase(), 0 if shifts is None else shifts[number])
        write_pages(root, f"G{number:02d}-M5", rows)


def packed_day(rows: list[dict]) -> array:
    packed = array("d")
    for row in rows:
        stamp = datetime.fromisoformat(row["time"])
        packed.extend((float(stamp.hour * 60 + stamp.minute), row["open"], row["high"], row["low"], row["close"], row["volume"]))
    return packed


def first_day_with(name: str, after: date) -> date:
    return next(day for day in (after + timedelta(days=offset) for offset in range(7)) if lab.scenario_for(day).name == name)


def at(day: date, hour: int = 15) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=timezone.utc)


def run(root: Path, day: date, *, config: BotConfig | None = None, hour: int = 15, **options) -> dict:
    return lab.run_strategy_lab(root, config or BotConfig(), now=at(day, hour), log_dir=root / "logs", **options)


def log_text(root: Path) -> str:
    return (root / "logs" / lab.LOG_FILE).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def archive(tmp_path_factory):
    root = tmp_path_factory.mktemp("lab-archive")
    first = first_day_with("baseline", date(2026, 12, 7))
    days = build_daily(root, first - timedelta(days=1))
    build_m5(root, days[-M5_DAYS:])
    return root, first


@pytest.fixture
def research(tmp_path, archive):
    """A private copy of the shared archive laid out as the bot's `research/` folder."""
    source, first = archive
    shutil.copytree(source / "webull", tmp_path / "webull")
    return tmp_path, first


# --- Daily replay math -----------------------------------------------------------------------------


def pick(long: bool = True, open_: float = 10.0, high: float = 11.0, low: float = 9.5, close: float = 10.5) -> lab.Pick:
    return lab.Pick("TEST", long, "momentum" if long else "fade", 0.5, open_, high, low, close)


def test_daily_trade_long_holds_to_the_close_and_measures_the_perfect_peak():
    trade = lab.daily_trade(1, pick(), FLAT, None)
    assert (trade.ret, trade.kind, trade.ceiling) == (pytest.approx(5.0), "close", pytest.approx(10.0))


def test_daily_trade_short_gains_when_the_day_falls():
    trade = lab.daily_trade(1, pick(long=False, high=10.4, low=9.0, close=9.5), FLAT, None)
    assert (trade.ret, trade.kind, trade.ceiling) == (pytest.approx(5.0), "close", pytest.approx(10.0))


def test_daily_trade_assumes_the_broker_stop_fills_whenever_the_range_touched_it():
    stopped = lab.daily_trade(1, pick(low=8.9, close=10.5), FLAT, 0.10)
    assert (stopped.kind, stopped.ret) == ("stop", pytest.approx(-10.0))
    untouched = lab.daily_trade(1, pick(low=9.1, close=10.5), FLAT, 0.10)
    assert (untouched.kind, untouched.ret) == ("close", pytest.approx(5.0))
    short = lab.daily_trade(1, pick(long=False, high=11.1, low=9.0, close=9.5), FLAT, 0.10)
    assert (short.kind, short.ret) == ("stop", pytest.approx(-10.0))


def test_daily_trade_charges_slippage_on_both_sides_and_late_entries_chase():
    paid = lab.daily_trade(1, pick(), lab.Scenario("slip", "", slippage=0.10), None)
    assert paid.ret == pytest.approx((10.5 * 0.999 / (10.0 * 1.001) - 1) * 100)
    late = lab.daily_trade(1, pick(), lab.Scenario("late", "", slippage=0.0, entry_drift=0.5), None)
    assert late.ret == pytest.approx(0.0)  # half of the open-to-high move (10 -> 10.5) is already gone, so entry is 10.5
    assert late.ceiling == pytest.approx((11 / 10.5 - 1) * 100)


def test_borrow_refusals_are_deterministic_and_only_skip_shorts():
    refused = [lab.borrow_denied(f"S{number}", 740_000 + number, 0.30) for number in range(400)]
    assert refused == [lab.borrow_denied(f"S{number}", 740_000 + number, 0.30) for number in range(400)]
    assert 0.2 < sum(refused) / len(refused) < 0.4
    assert not lab.borrow_denied("ANY", 1, 0)
    scenario = lab.Scenario("refused", "", borrow_denied=1.0)
    ranked = (pick(long=False), pick(long=True))
    assert lab._first_allowed(ranked, 1, scenario) is ranked[1]
    assert lab._first_allowed(ranked[:1], 1, scenario) is None


def test_replay_sends_the_fallback_only_when_main_found_nothing_and_never_gives_it_a_stop():
    short_day = pick(long=False, high=10.2, low=9.0, close=9.5)
    days = [lab.DayPicks(1, 20, (pick(),), (short_day,), ()), lab.DayPicks(2, 20, (), (short_day,), ())]
    trades = lab.replay_trades(days, FLAT, BotConfig())
    assert [trade.ordinal for trade in trades["main"]] == [1]
    assert [trade.ordinal for trade in trades["fallback_needed"]] == [2]
    assert [trade.ordinal for trade in trades["fallback_all"]] == [1, 2]
    assert {trade.kind for trade in trades["fallback_all"]} == {"close"}
    deep = lab.DayPicks(3, 20, (), (pick(long=False, high=12.0, low=9.0, close=9.5),), ())  # +20% against a short
    assert lab.replay_trades([deep], FLAT, BotConfig())["fallback_all"][0].kind == "close"


@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("long", [False, True])
def test_replay_skips_unaffordable_picks_and_uses_cash_left_after_losses(fallback, long):
    def roster(day, picks):
        return lab.DayPicks(day, 10, () if fallback else picks, picks if fallback else (), ())

    costly = pick(long=long, open_=1000)._replace(symbol="COSTLY")
    loss = pick(long=long, open_=50, high=56, low=44, close=45 if long else 55)._replace(symbol="LOSS")
    expensive = pick(long=long, open_=95)._replace(symbol="TOO_MUCH")
    cheap = pick(long=long, open_=40, high=40, low=40, close=40)._replace(symbol="CHEAP")
    days = [roster(1, (costly, loss)), roster(2, (expensive, cheap))]
    replay = lab.replay_trades(days, FLAT, regular_session_strategy(BotConfig()), starting_cash=100)
    trades = replay["fallback_needed" if fallback else "main"]
    assert [trade.symbol for trade in trades] == ["LOSS", "CHEAP"]
    assert trades[0].ret == pytest.approx(-10)
    if fallback:
        assert [trade.symbol for trade in replay["fallback_all"]] == ["LOSS", "CHEAP"]
        assert {trade.kind for trade in trades} == {"close"}


def test_replay_uses_affordable_fallback_when_every_main_pick_is_too_expensive():
    costly = pick(open_=101)
    cheap = pick(long=False, open_=0.5, high=0.5, low=0.4, close=0.4)._replace(symbol="PENNY")
    day = lab.DayPicks(1, 10, (costly,), (cheap,), ())
    replay = lab.replay_trades([day], FLAT, regular_session_strategy(BotConfig()), starting_cash=100)
    assert not replay["main"]
    assert replay["fallback_needed"][0].symbol == "PENNY"


def test_replay_checks_stressed_entry_cost_and_stops_when_no_share_is_affordable():
    scenario = lab.Scenario("slip", "", slippage=0.35)
    costly = pick(open_=100, high=100, low=100, close=100)._replace(symbol="BOUNDARY")
    cheap = pick(open_=50, high=50, low=50, close=50)._replace(symbol="AFFORDABLE")
    days = [lab.DayPicks(1, 10, (costly, cheap), (), ())]
    assert lab.replay_trades(days, scenario, BotConfig(), starting_cash=100)["main"][0].symbol == "AFFORDABLE"
    assert lab.replay_trades(days, scenario, BotConfig(), starting_cash=49)["main"] == []
    for cash in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="starting cash"):
            lab.replay_trades(days, scenario, BotConfig(), starting_cash=cash)


def test_summaries_report_win_rate_sides_years_and_a_bootstrap_range():
    start = date(2025, 12, 29).toordinal()
    trades = [lab.Trade(start + index, "T", index % 2 == 0, "momentum", 1.0 if index % 4 else -2.0, "close", 3.0)
              for index in range(40)]
    summary = lab.summarize(trades, bootstrap_seed=3)
    assert (summary["trades"], summary["win_rate"], summary["stop_rate"]) == (40, 75.0, 0.0)
    assert set(summary["years"]) == {"2025", "2026"}
    assert {"long", "short", "profiles", "median_return", "ceiling_mean"} <= set(summary)
    low, middle, high = summary["win_rate_5_50_95"]
    assert low <= middle <= high
    assert lab.summarize([]) == {"trades": 0}


# --- Loading and the 09:25 proxy ---------------------------------------------------------------------


def test_loader_skips_bad_rows_unfinished_days_and_thin_symbols(tmp_path):
    days = weekdays(date(2026, 12, 4), 20)
    rows = [daily_row("AAA", day, 10, 11, 9, 10, 1000) for day in days]
    rows[3] = daily_row("AAA", days[3], 10, 9, 11, 10, 1000)  # high below low
    rows[4]["close"] = float("nan")
    rows[5]["volume"] = -1
    write_pages(tmp_path, "AAA-D", rows)
    (tmp_path / "webull" / "bars" / "AAA-D" / "junk.json").write_text("{not json", encoding="utf-8")
    write_pages(tmp_path, "THIN-D", [daily_row("THIN", day, 10, 11, 9, 10, 1000) for day in days[:5]])
    write_pages(tmp_path, "BAD$-D", [daily_row("BAD$", day, 10, 11, 9, 10, 1000) for day in days])
    store = lab.load_daily(tmp_path / "webull" / "bars", days[-2].toordinal())
    assert [bars.symbol for bars in store.bars] == ["AAA"]
    assert store.bad_rows == 3
    kept = [date.fromordinal(day) for day in store.bars[0].day]
    assert days[-1] not in kept and days[-2] in kept and days[3] not in kept
    assert store.span() == (days[0], days[-2])
    assert lab.load_daily(tmp_path / "missing", 1).span() is None


def test_day_snapshot_is_the_open_against_yesterday_with_yesterdays_volume(tmp_path):
    days = weekdays(date(2026, 12, 4), 13)
    rows = [daily_row("AAA", day, 10, 10.5, 9.5, 10, 1000 + 100 * index) for index, day in enumerate(days)]
    rows[-1].update(open=10.5, high=11.5, low=10.2, close=11.0)
    write_pages(tmp_path, "AAA-D", rows)
    store = lab.load_daily(tmp_path / "webull" / "bars", days[-1].toordinal())
    snapshots, sessions = lab.day_snapshots(store, days[-1].toordinal())
    (snapshot,) = snapshots
    assert (snapshot.price, snapshot.previous_close) == (10.5, 10)
    assert snapshot.change_percent == pytest.approx(5.0)
    assert snapshot.volume == 1000 + 100 * 11  # the prior session
    assert snapshot.average_volume == int(sum(1000 + 100 * index for index in range(1, 11)) / 10)  # the ten before it
    assert (snapshot.day_low, snapshot.day_high) == (10, 10.5)
    assert snapshot.live_quote_available is False
    assert sessions["AAA"] == (10.5, 11.5, 10.2, 11.0)
    assert lab.day_snapshots(store, days[0].toordinal()) == ([], {})  # no history yet


def test_a_symbol_dark_for_more_than_five_days_is_not_a_pre_open_read(tmp_path):
    days = weekdays(date(2026, 12, 4), 12)
    rows = [daily_row("AAA", day, 10, 10.5, 9.5, 10, 1000) for day in days]
    for gap, expected in ((3, 1), (8, 0)):
        late = days[-1] + timedelta(days=gap)
        root = tmp_path / f"gap{gap}"
        write_pages(root, "AAA-D", rows + [daily_row("AAA", late, 10.5, 11, 10, 10.8, 1000)])
        store = lab.load_daily(root / "webull" / "bars", late.toordinal())
        assert len(lab.day_snapshots(store, late.toordinal())[0]) == expected


def snapshot(symbol: str, price: float, change: float, volume: int, average: int, low: float, high: float) -> MarketSnapshot:
    return MarketSnapshot(symbol, price, change, volume, average, price, price, low, high, live_quote_available=False)


READS = [
    snapshot("MOM", 10.0, 3.0, 5_000_000, 1_000_000, 9.7, 10.0),  # gap up on heavy volume, at the high
    snapshot("PRE", 10.0, 1.0, 5_000_000, 1_000_000, 9.9, 10.5),  # quiet and low in its range
    snapshot("LOS", 10.0, -4.0, 5_000_000, 1_000_000, 10.0, 10.4),  # gap down, at the low
    snapshot("FAD", 10.0, 6.0, 5_000_000, 1_000_000, 9.4, 10.6),  # extended and off the high
    snapshot("DUL", 10.0, 3.0, 900_000, 1_000_000, 9.7, 10.0),  # no volume surge
]


def test_the_main_roster_uses_the_live_screens_best_score_first():
    ranked = lab.rank_main(READS, regular_session_strategy(BotConfig()))
    scores = [item.score for item, _ in ranked]
    assert scores == sorted(scores, reverse=True)
    assert {item.snapshot.symbol: profile for item, profile in ranked} == {
        "PRE": "prepop", "LOS": "loser", "MOM": "momentum", "FAD": "momentum"}  # DUL has no volume surge


def test_fallback_ranks_the_weakest_read_first_and_trades_the_inverse_side():
    reads = READS + [snapshot("THIN", 10.0, 1.0, 100, 1000, 9.9, 10.5)]
    ranked = lab.rank_fallback(reads, regular_session_strategy(BotConfig()))
    scores = [score for score, _, _ in ranked]
    assert scores == sorted(scores)
    sides = {item.symbol: long for _, item, long in ranked}
    assert set(sides) == {"MOM", "PRE", "LOS", "FAD", "DUL"}  # THIN is below the loose volume floor
    assert sides["LOS"] is True  # a bearish read is bought
    assert [sides[name] for name in ("MOM", "PRE", "FAD", "DUL")] == [False] * 4  # a bullish read is shorted
    assert not lab.rank_fallback([snapshot("FLAT", 10.0, 0.0, 1_000_000, 1_000_000, 10.0, 10.0)], BotConfig())  # no read at all


@pytest.mark.parametrize("price", [0.50, 300.0])
def test_lab_ranks_main_and_inverse_fallback_outside_saved_price_band(price):
    config = regular_session_strategy(BotConfig(min_symbol_price=2, max_symbol_price=5))
    reads = [snapshot("LONG", price, 3, 5_000_000, 1_000_000, price * 0.97, price),
             snapshot("SHORT", price, -4, 5_000_000, 1_000_000, price, price * 1.04)]
    assert {item.snapshot.symbol for item, _ in lab.rank_main(reads, config)} == {"LONG", "SHORT"}
    assert {item.symbol: long for _, item, long in lab.rank_fallback(reads, config)} == {"LONG": False, "SHORT": True}


def test_day_rosters_keep_affordable_candidates_beyond_the_first_five(monkeypatch):
    config = regular_session_strategy(BotConfig())
    reads = [snapshot(f"S{i}", 200 if i < 6 else 50, 3, 5_000_000, 1_000_000, 1, 200) for i in range(7)]
    sessions = {item.symbol: (item.price,) * 4 for item in reads}
    monkeypatch.setattr(lab, "MIN_DAY_SYMBOLS", 1)
    monkeypatch.setattr(lab, "day_snapshots", lambda *args: (reads, sessions))
    monkeypatch.setattr(lab, "rank_main",
                        lambda *args: [(lab.RankedCandidate(item, 1), "momentum") for item in reads])
    monkeypatch.setattr(lab, "rank_fallback", lambda *args: [(1, item, False) for item in reads])
    store = lab.DailyStore()
    store.by_day[1] = []
    days = lab.build_day_picks(store, config, 2)
    replay = lab.replay_trades(days, FLAT, config, starting_cash=100)
    assert [trade.symbol for trade in replay["main"]] == ["S6"]
    assert [trade.symbol for trade in replay["fallback_all"]] == ["S6"]


# --- Five-minute peak simulation --------------------------------------------------------------------


def bars(*rows: tuple) -> list[tuple[float, float, float, float]]:
    return [tuple(float(value) for value in row) for row in rows]


def test_peak_exit_fires_when_price_gives_back_the_reversal_from_the_best_price():
    path = bars((100, 101, 100, 101), (101, 103, 101, 103), (103, 103, 101.5, 102), (102, 102, 100, 100))
    entry, exit_price, kind = lab.simulate_exit(path, True, 1.0, stop_fraction=0.10, slippage=0.0)
    assert (entry, kind, exit_price) == (100, "peak", pytest.approx(103 * 0.99))
    entry, exit_price, _ = lab.simulate_exit(path, True, 1.0, stop_fraction=0.10, slippage=0.10)
    assert entry == pytest.approx(100.1) and exit_price == pytest.approx(103 * 0.99 * 0.999)


def test_a_bar_that_sets_the_high_and_closes_off_it_exits_at_the_level_not_the_close():
    path = bars((100, 105, 100, 103.5), (103.5, 104, 103, 103))
    _, exit_price, kind = lab.simulate_exit(path, True, 1.0, stop_fraction=0.10, slippage=0.0)
    assert (kind, exit_price) == ("peak", pytest.approx(105 * 0.99))


def test_gap_through_exits_at_the_bars_worst_price_but_never_beyond_the_broker_stop():
    path = bars((100, 104, 100, 104), (101, 101.5, 95, 96))
    _, plain, _ = lab.simulate_exit(path, True, 1.0, stop_fraction=0.10, slippage=0.0)
    assert plain == 101  # the bar opened below the 102.96 level, so that is the fill
    _, worst, kind = lab.simulate_exit(path, True, 1.0, stop_fraction=0.10, slippage=0.0, gap_through=True)
    assert (kind, worst) == ("peak", 95)
    path = bars((100, 100.5, 100, 100.2), (100.2, 100.3, 80, 85))
    _, floored, _ = lab.simulate_exit(path, True, 1.0, stop_fraction=0.10, slippage=0.0, gap_through=True)
    assert floored == pytest.approx(90.0)


def test_short_exit_mirrors_the_long_rules_and_the_stop_sits_above_entry():
    path = bars((100, 100, 97, 98), (98, 99.5, 98, 99.5))
    entry, exit_price, kind = lab.simulate_exit(path, False, 1.0, stop_fraction=0.10, slippage=0.0)
    assert (entry, kind, exit_price) == (100, "peak", pytest.approx(97 * 1.01))
    _, stopped, kind = lab.simulate_exit(bars((100, 111, 100, 110)), False, 5.0, stop_fraction=0.02, slippage=0.0)
    assert (kind, stopped) == ("stop", pytest.approx(102.0))


def test_a_trade_that_never_reverses_leaves_at_the_last_close_and_is_not_a_peak():
    path = bars((100, 101, 100, 101), (101, 102, 101, 102), (102, 103, 102, 103))
    _, exit_price, kind = lab.simulate_exit(path, True, 2.5, stop_fraction=0.10, slippage=0.10)
    assert (kind, exit_price) == ("close", pytest.approx(103 * 0.999))


def test_samples_are_graded_with_the_live_peak_rule_including_the_range_tolerance():
    config = BotConfig()
    sample = lab.M5Day(1, "TEST", True, bars_from(staircase()))
    tape = lab.simulate_samples([sample], (1.0, 1.25, 2.5), FLAT, config)
    early, rides, wide = (tape.table[value][0] for value in (1.0, 1.25, 2.5))
    assert (early.hit, early.triggered) == (False, True)  # gives up at the first 1.1% pullback, far below the day's high
    assert (rides.hit, rides.triggered) == (True, True)
    assert rides.ret > early.ret
    assert wide.hit  # 2.5% off the high is inside the allowance: 20% of a 14% day range is 2.8%
    strict = lab.simulate_samples([sample], (2.5,), FLAT, replace(config, peak_review_range_fraction=0.0))
    assert not strict.table[2.5][0].hit  # with a flat 1% tolerance the same exit is a miss


def test_samples_honor_the_borrow_desk_and_the_late_entry_scenarios():
    config = BotConfig()
    long_day = lab.M5Day(1, "TEST", True, bars_from(staircase()))
    short_day = lab.M5Day(1, "TEST", False, long_day.bars)
    refused = lab.simulate_samples([short_day, long_day], (1.0,), lab.Scenario("r", "", borrow_denied=1.0), config)
    assert refused.days == [1] and len(refused.table[1.0]) == 1  # only the long was tried
    delayed = lab.simulate_samples([lab.M5Day(1, "TEST", True, long_day.bars[:7])], (1.0,), lab.Scenario("d", "", entry_delay_bars=3), config)
    assert delayed.days == []  # fewer than the minimum bars remain after the delay


def test_peak_samples_skip_unaffordable_entries_including_slippage_and_late_entries():
    path = bars_from(staircase())
    cheap = lab.M5Day(1, "AFFORDABLE", True, path)
    costly = lab.M5Day(1, "TOO_MUCH", True, [tuple(value * 3 for value in row) for row in path])
    config = regular_session_strategy(BotConfig())
    assert lab.simulate_samples([costly, cheap], (1.0,), FLAT, config, starting_cash=150).symbols == ["AFFORDABLE"]
    assert not lab.simulate_samples([cheap], (1.0,), SCENARIO["wide_slippage"], config, starting_cash=100).symbols
    late = lab.Scenario("late", "", entry_delay_bars=10)
    assert not lab.simulate_samples([cheap], (1.0,), late, config, starting_cash=100).symbols  # fewer than the minimum bars remain after the delay


# --- Calibration and promotion gates -----------------------------------------------------------------


def tape_with(rates: dict[float, tuple[float, float]], samples: int = 400, days: int = 80, returns: dict | None = None) -> lab.Tape:
    """A tape where value v hits (training %, validation %) of the time; the first samples of each half are the hits."""
    day_of = sorted(100 + index * days // samples for index in range(samples))
    train, valid = lab._split(day_of)
    table = {}
    for value, (train_rate, valid_rate) in rates.items():
        ret = (returns or {}).get(value, 0.0)
        outcomes = [lab.Outcome(False, ret, True)] * samples
        for indices, rate in ((train, train_rate), (valid, valid_rate)):
            for position, index in enumerate(indices):
                outcomes[index] = lab.Outcome(position < len(indices) * rate / 100, ret, True)
        table[value] = outcomes
    return lab.Tape(day_of, ["T"] * samples, table)


def test_tuning_waits_until_there_are_enough_samples_and_days():
    result = lab.tune(tape_with({1.0: (50, 50), 1.5: (90, 90)}, samples=100, days=30), 1.0)
    assert result["status"] == "insufficient_data" and not result["candidate"]
    assert "training samples" in result["reason"]


def test_a_candidate_must_beat_the_current_value_by_two_points_on_both_halves():
    both = lab.tune(tape_with({1.0: (50, 50), 1.5: (60, 60)}), 1.0)
    assert both["candidate"] and both["best"] == 1.5
    only_training = lab.tune(tape_with({1.0: (50, 60), 1.5: (60, 61)}), 1.0)
    assert not only_training["candidate"] and "required on both" in only_training["reason"]
    assert not lab.tune(tape_with({1.0: (50, 50), 1.5: (51, 51)}), 1.0)["candidate"]
    leader = lab.tune(tape_with({1.0: (70, 70), 1.5: (60, 60)}), 1.0)
    assert not leader["candidate"] and "already leads" in leader["reason"]


def test_more_peak_hits_do_not_justify_a_clearly_worse_return():
    result = lab.tune(tape_with({1.0: (50, 50), 1.5: (60, 60)}, returns={1.0: 1.0, 1.5: 0.2}), 1.0)
    assert not result["candidate"] and "return" in result["reason"]


def test_ties_on_hit_rate_prefer_the_better_return_then_the_value_nearest_the_current():
    tape = tape_with({1.0: (50, 50), 1.25: (70, 70), 1.5: (70, 70), 2.0: (70, 70)}, returns={1.25: 0.5, 1.5: 0.9, 2.0: 0.9})
    assert lab.tune(tape, 1.0)["best"] == 1.5


def test_stress_scenarios_use_their_own_rules():
    base = tape_with({1.0: (50, 50), 1.5: (60, 60)})
    boot = lab.stress_check(SCENARIO["bootstrap"], base, None, 1.0, 1.5, seed=1)
    assert boot["passed"] and boot["better_share"] >= lab.BOOTSTRAP_PASS
    worse = tape_with({1.0: (60, 60), 1.5: (50, 50)})
    assert not lab.stress_check(SCENARIO["bootstrap"], worse, None, 1.0, 1.5, seed=1)["passed"]
    recent = lab.stress_check(SCENARIO["recent_regime"], base, None, 1.0, 1.5, seed=1)
    assert recent["passed"] and recent["samples"] < len(base.days)
    wide = SCENARIO["wide_slippage"]
    assert not lab.stress_check(wide, base, tape_with({1.0: (50, 50), 1.5: (45, 45)}), 1.0, 1.5, seed=1)["passed"]
    assert lab.stress_check(wide, base, tape_with({1.0: (50, 50), 1.5: (49.1, 49.1)}), 1.0, 1.5, seed=1)["passed"]  # within one point
    assert not lab.stress_check(wide, base, tape_with({1.0: (50, 50), 1.5: (48, 48)}), 1.0, 1.5, seed=1)["passed"]


def candidate_tuning(best: float = 1.25, current: float = 1.0) -> dict:
    return {"status": "ok", "candidate": True, "best": best, "reason": "better", "samples": 400, "days": 80,
            "rows": {best: {"train": {"hit": 80.0}, "valid": {"hit": 78.0}}, current: {"train": {"hit": 20.0}, "valid": {"hit": 19.0}}}}


def test_a_value_is_published_only_after_the_baseline_and_two_other_scenarios_pass():
    state, passing, day = lab._fresh_state(), {"passed": True}, date(2026, 12, 7)
    first = lab.advance(state, day, SCENARIO["baseline"], 1.0, candidate_tuning(), None)
    assert first["action"] == "candidate" and "(1/3 scenarios)" in first["note"] and state["published"] is None
    second = lab.advance(state, day + timedelta(days=1), SCENARIO["wide_slippage"], 1.0, candidate_tuning(), passing)
    assert second["action"] == "candidate" and "(2/3 scenarios)" in second["note"]
    repeat = lab.advance(state, day + timedelta(days=8), SCENARIO["wide_slippage"], 1.0, candidate_tuning(), passing)
    assert repeat["action"] == "candidate" and "(2/3 scenarios)" in repeat["note"]  # the same scenario twice is still one pass
    third = lab.advance(state, day + timedelta(days=9), SCENARIO["borrow_denied"], 1.0, candidate_tuning(), passing)
    assert third["action"] == "published"
    assert state["published"]["peak_reversal_percent"] == 1.25
    assert state["published"]["evidence"]["previous_value"] == 1.0
    assert state["candidates"] == {}
    again = lab.advance(state, day + timedelta(days=10), SCENARIO["baseline"], 1.0, candidate_tuning(), None)
    assert again["action"] == "already_published"


def test_a_failed_stress_scenario_rejects_the_candidate_and_holds_it_for_a_week():
    state, day = lab._fresh_state(), date(2026, 12, 7)
    lab.advance(state, day, SCENARIO["baseline"], 1.0, candidate_tuning(), None)
    rejected = lab.advance(state, day + timedelta(days=1), SCENARIO["wide_slippage"], 1.0, candidate_tuning(), {"passed": False})
    assert rejected["action"] == "rejected" and state["candidates"] == {}
    held = lab.advance(state, day + timedelta(days=2), SCENARIO["baseline"], 1.0, candidate_tuning(), None)
    assert held["action"] == "cooling_down"
    after = lab.advance(state, day + timedelta(days=1 + lab.COOLDOWN_DAYS + 1), SCENARIO["baseline"], 1.0, candidate_tuning(), None)
    assert after["action"] == "candidate"


def test_old_scenario_passes_expire_and_missing_data_or_no_candidate_change_nothing():
    state, day = lab._fresh_state(), date(2026, 12, 7)
    lab.advance(state, day, SCENARIO["baseline"], 1.0, candidate_tuning(), None)
    lab.advance(state, day + timedelta(days=1), SCENARIO["wide_slippage"], 1.0, candidate_tuning(), {"passed": True})
    later = day + timedelta(days=lab.PASS_TTL_DAYS + 2)
    outcome = lab.advance(state, later, SCENARIO["borrow_denied"], 1.0, candidate_tuning(), {"passed": True})
    assert outcome["action"] == "candidate" and "(2/3 scenarios)" in outcome["note"]  # the stale passes no longer count
    waiting = lab.advance(state, later, SCENARIO["baseline"], 1.0, {"status": "insufficient_data", "reason": "thin"}, None)
    assert waiting["action"] == "waiting"
    kept = lab.advance(state, later, SCENARIO["baseline"], 1.0, {"status": "ok", "best": None, "candidate": False, "reason": "no edge"}, None)
    assert kept["action"] == "kept" and state["published"] is None


def test_every_scenario_gets_its_turn_in_a_week_whether_or_not_the_market_is_open():
    week = [lab.scenario_for(date(2026, 12, 5) + timedelta(days=offset)).name for offset in range(7)]  # a Saturday first
    assert sorted(week) == sorted(scenario.name for scenario in lab.SCENARIOS)
    assert lab.scenario_for(date(2026, 12, 5)) is lab.scenario_for(date(2026, 12, 12))


def test_state_from_another_epoch_or_lab_version_starts_over_and_bad_values_are_dropped(tmp_path):
    path = tmp_path / lab.STATE_FILE
    good = {**lab._fresh_state(), "history": [{"day": "2026-12-07", "scenario": "baseline", "action": "kept", "note": "x"}],
            "published": {"peak_reversal_percent": 1.25, "at": "2026-12-07", "scenarios": [], "evidence": {}}}
    path.write_text(json.dumps(good), encoding="utf-8")
    assert lab._load_state(tmp_path)["published"]["peak_reversal_percent"] == 1.25
    for change in ({"strategy_epoch": "premarket-v1"}, {"lab_version": 99}, {"version": 2}, {"candidates": []}):
        path.write_text(json.dumps({**good, **change}), encoding="utf-8")
        assert lab._load_state(tmp_path) == lab._fresh_state()
    for bad in (99, 0.1, True, float("nan"), "1.2", None):
        path.write_text(json.dumps({**good, "published": {"peak_reversal_percent": bad}}), encoding="utf-8")
        state = lab._load_state(tmp_path)
        assert state["published"] is None and state["history"] == good["history"]
    path.write_text("{broken", encoding="utf-8")
    assert lab._load_state(tmp_path) == lab._fresh_state()
    assert [lab.valid_peak_value(value) for value in (0.4, 1.0, 2.5, 0.39, 2.51, True, "1", None, float("inf"))] == [True] * 3 + [False] * 6


def test_findings_name_the_one_published_parameter_and_the_latest_decision():
    state = lab._fresh_state()
    moment = datetime(2026, 12, 7, 10, tzinfo=EASTERN)
    empty = lab.findings_payload(state, moment, "abc")
    assert empty["parameters"] == {} and empty["summary"] == "no strategy lab decision yet"
    state["history"].append({"day": "2026-12-07", "scenario": "baseline", "action": "kept", "note": "no edge"})
    state["published"] = {"peak_reversal_percent": 1.25, "evidence": {"samples": 400}}
    payload = lab.findings_payload(state, moment, "abc")
    assert payload["parameters"] == {"peak_reversal_percent": 1.25} and payload["evidence"] == {"samples": 400}
    assert payload["summary"] == "2026-12-07 baseline: peak_reversal_percent kept - no edge"
    assert (payload["generated_at"], payload["checked_at"]) == ("2026-12-07", moment.isoformat())
    assert lab_parameters(payload) == {"peak_reversal_percent": 1.25}


# --- Stamp convention and the exchange calendar -------------------------------------------------------


def test_stamp_convention_needs_clear_evidence_before_shifting_anything():
    assert lab.stamp_convention(3, 2) == ("assumed_start", 0)
    assert lab.stamp_convention(90, 10) == ("start", 0)
    assert lab.stamp_convention(10, 90) == ("end", 5)
    assert lab.stamp_convention(55, 45) == ("unclear", 0)


def test_edge_votes_compare_the_open_and_closing_bars_with_their_neighbors():
    def pack(volumes: dict[int, float]) -> array:
        packed = array("d")
        for minute in sorted(volumes):
            packed.extend((float(minute), 10.0, 10.5, 9.5, 10.0, volumes[minute]))
        return packed

    start_stamped = pack({570: 800_000, 575: 100_000, 955: 500_000, 960: 50_000})
    end_stamped = pack({570: 200_000, 575: 800_000, 955: 100_000, 960: 500_000})
    assert lab.edge_votes(start_stamped, 960) == (2, 0)
    assert lab.edge_votes(end_stamped, 960) == (0, 2)
    assert lab.edge_votes(start_stamped, 780) == (1, 0)  # an early close has no 15:55 pair
    assert lab.edge_votes(pack({570: 5, 575: 5}), 960) == (0, 0)  # equal volumes prove nothing


def test_regular_bars_need_the_open_bar_and_ninety_percent_coverage():
    rows = m5_rows("T", date(2026, 12, 2), staircase())
    packed = packed_day(rows)
    assert len(lab.regular_bars(packed, 0, 960)) == 78  # the extended-hours bars are left out
    assert len(lab.regular_bars(packed, 0, 780)) == 42  # an early close ends at 13:00
    assert lab.regular_bars(packed[6 * 3:], 0, 960) is None  # no 09:30 bar
    assert lab.regular_bars(packed[:6 * 60], 0, 960) is None  # most of the afternoon is missing
    end_stamped = packed_day(m5_rows("T", date(2026, 12, 2), staircase(), stamp_shift=5))
    assert len(lab.regular_bars(end_stamped, 5, 960)) == 78


def test_samples_follow_the_exchange_calendar_for_holidays_and_early_closes(tmp_path):
    days = [date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)]  # Wednesday, Thanksgiving, the early close
    assert [lab._close_minute(day.toordinal()) for day in days] == [960, None, 780]
    rows = []
    for day in days:
        rows += m5_rows("G00", day, staircase())
    write_pages(tmp_path, "G00-M5", rows)
    picks = [lab.DayPicks(day.toordinal(), 10, (), (), (("G00", True),)) for day in days]
    collected = lab.collect_m5_samples(tmp_path / "webull" / "bars", picks, days[0].toordinal() - 1)
    assert {date.fromordinal(sample.ordinal): len(sample.bars) for sample in collected["samples"]} == {
        date(2026, 11, 25): 78, date(2026, 11, 27): 42}


def test_peak_rosters_and_sample_caps_do_not_hide_the_next_affordable_symbol(tmp_path):
    reads = [snapshot(f"A{i:02}", 200, 3, 5_000_000, 1_000_000, 194, 200) for i in range(26)]
    reads.append(snapshot("Z", 50, 3, 5_000_000, 1_000_000, 48.5, 50))
    assert lab.rank_explosive(reads, regular_session_strategy(BotConfig()), buying_power=100) == (("Z", True),)
    day = date(2026, 11, 25)
    symbols = [(item.symbol, True) for item in reads[:10] + reads[-1:]]
    for symbol, _ in symbols:
        write_pages(tmp_path, f"{symbol}-M5", m5_rows(symbol, day, staircase(50 if symbol == "Z" else 200)))
    picks = [lab.DayPicks(day.toordinal(), 11, (), (), tuple(symbols))]
    collected = lab.collect_m5_samples(tmp_path / "webull" / "bars", picks, day.toordinal() - 1, starting_cash=100)
    assert [sample.symbol for sample in collected["samples"]] == ["Z"]


# --- The whole lab on a synthetic archive ------------------------------------------------------------


def test_three_scenarios_publish_a_better_reversal_the_bot_can_read(research):
    root, first = research
    reports = [run(root, first + timedelta(days=offset)) for offset in range(3)]
    assert [report["scenario"]["name"] for report in reports] == ["baseline", "wide_slippage", "borrow_denied"]
    assert {report["status"] for report in reports} == {"ok"}
    decisions = [report["peak"]["decision"] for report in reports]
    assert [item["action"] for item in decisions] == ["candidate", "candidate", "published"]
    assert "(1/3 scenarios)" in decisions[0]["note"] and "(2/3 scenarios)" in decisions[1]["note"]
    for report in reports:
        json.dumps(report, allow_nan=False)

    peak, data = reports[-1]["peak"], reports[-1]["data"]
    assert peak["samples"] >= 400 and peak["days"] >= 40 and peak["status"] == "ok"
    assert peak["table"]["1.25"]["valid"]["hit"] == 100.0 and peak["table"]["1"]["valid"]["hit"] == 0.0
    assert data["m5"]["stamp_convention"] == "start"
    assert data["daily"]["symbols"] == SYMBOLS and data["daily"]["bad_rows"] == 0
    # The daily replay uses the real screens: longs bought at the gap lose when the day fades, shorts win.
    assert reports[0]["main"]["baseline"]["trades"] > 0 and reports[0]["main"]["baseline"]["win_rate"] == 0.0
    fallback = reports[0]["fallback"]["baseline"]
    assert fallback["all_days"]["win_rate"] == 100.0
    assert 0 < fallback["needed_days"]["trades"] < fallback["all_days"]["trades"]

    findings = json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))
    assert findings["parameters"] == {"peak_reversal_percent": 1.25}
    assert lab_parameters(findings) == {"peak_reversal_percent": 1.25}
    assert findings["evidence"]["previous_value"] == 1.0
    assert "peak_reversal_percent published" in findings["summary"]
    state = json.loads((root / lab.STATE_FILE).read_text(encoding="utf-8"))
    assert state["published"]["scenarios"] == ["baseline", "borrow_denied", "wide_slippage"]
    assert [item["action"] for item in state["history"]] == ["candidate", "candidate", "published"]
    assert not (root / lab.ERROR_FILE).exists()

    text = log_text(root)
    for tag in ("lab_start", "lab_affordability", "lab_data", "lab_main", "lab_fallback", "lab_recent", "lab_peak", "lab_peak_table",
                "lab_stress", "lab_decision", "lab_limits"):
        assert f"[{tag}]" in text, tag
    assert "peak_reversal_percent published" in text


def test_a_value_the_lab_already_leads_with_is_kept_and_nothing_is_published(research):
    root, first = research
    report = run(root, first, config=BotConfig(peak_reversal_percent=1.25))
    assert report["peak"]["decision"]["action"] == "kept"
    assert report["current_peak_reversal_percent"] == 1.25
    assert json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))["parameters"] == {}


def test_end_stamped_bars_are_shifted_back_so_the_answer_does_not_change(tmp_path):
    first = first_day_with("baseline", date(2026, 12, 7))
    build_m5(tmp_path, build_daily(tmp_path, first - timedelta(days=1))[-M5_DAYS:], shifts=[5] * SYMBOLS)
    report = run(tmp_path, first)
    info = report["data"]["m5"]
    assert info["stamp_convention"] == "end" and info["stamp_votes"]["end"] > info["stamp_votes"]["start"]
    assert report["peak"]["decision"]["action"] == "candidate"
    assert report["peak"]["table"]["1.25"]["valid"]["hit"] == 100.0
    assert "END-stamped" in log_text(tmp_path)


def test_stamps_that_cannot_be_told_apart_skip_tuning_instead_of_guessing(tmp_path):
    first = first_day_with("baseline", date(2026, 12, 7))
    build_m5(tmp_path, build_daily(tmp_path, first - timedelta(days=1))[-M5_DAYS:], shifts=[0] * 5 + [5] * 5)
    report = run(tmp_path, first)
    assert report["data"]["m5"]["stamp_convention"] == "unclear"
    assert report["peak"] == {"status": "stamp_convention_unclear"}
    assert json.loads((tmp_path / lab.STATE_FILE).read_text(encoding="utf-8"))["history"][-1]["action"] == "waiting"
    assert json.loads((tmp_path / lab.FINDINGS_FILE).read_text(encoding="utf-8"))["parameters"] == {}
    assert "peak tuning skipped" in log_text(tmp_path)


def test_without_five_minute_history_the_lab_still_replays_daily_bars_and_waits(research):
    root, first = research
    for folder in (root / "webull" / "bars").glob("*-M5"):
        shutil.rmtree(folder)
    report = run(root, first)
    assert report["status"] == "ok" and report["main"]["baseline"]["trades"] > 0
    assert report["peak"]["status"] == "insufficient_data" and report["peak"]["samples"] == 0
    assert report["peak"]["decision"]["action"] == "waiting"
    assert json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))["parameters"] == {}


def test_an_empty_archive_waits_for_the_collector_and_says_so(tmp_path):
    report = run(tmp_path, date(2026, 12, 7))
    assert report["status"] == "waiting_for_data"
    assert report["data"]["daily"]["symbols"] == 0
    findings = json.loads((tmp_path / lab.FINDINGS_FILE).read_text(encoding="utf-8"))
    assert findings["parameters"] == {} and "waiting" in findings["summary"]
    assert "[lab_decision] waiting for data" in log_text(tmp_path)


def test_a_second_pass_does_nothing_until_there_is_new_data_and_six_hours_have_passed(research):
    root, first = research
    one = run(root, first)
    assert run(root, first, hour=16)["generated_at"] == one["generated_at"]
    assert "no new data" in log_text(root) and "nothing to redo" in log_text(root)
    write_pages(root, "G00-D", [daily_row("G00", first, 9, 10, 8, 9, 1000)])  # a new page: the data changed
    assert run(root, first, hour=17)["generated_at"] == one["generated_at"]  # but only two hours have passed
    assert "the data changed but the last run was only" in log_text(root)
    assert run(root, first, hour=22)["generated_at"] != one["generated_at"]  # seven hours later it runs again


def test_changing_lab_cash_replays_the_archive_without_reusing_other_budget_evidence(research):
    root, first = research
    one = run(root, first)
    assert one["peak"]["decision"]["action"] == "candidate"
    two = run(root, first, hour=16, starting_cash=50)
    assert two["run_key"] != one["run_key"]
    assert two["starting_cash"] == 50
    assert two["peak"]["samples"] == 0  # the synthetic M5 entry is $100
    state = json.loads((root / lab.STATE_FILE).read_text(encoding="utf-8"))
    assert state["starting_cash"] == 50 and state["candidates"] == {}
    assert "simulated starting cash=$50.00" in log_text(root)


def test_an_exhausted_time_budget_publishes_nothing_and_is_retried_later(research):
    root, first = research
    report = run(root, first, budget_seconds=-1.0)
    assert report["status"] == "time_budget_exceeded"
    assert json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))["parameters"] == {}
    assert "time budget exhausted" in log_text(root)
    assert run(root, first, hour=16)["status"] == "time_budget_exceeded"  # not retried within the minimum gap
    assert run(root, first, hour=22)["status"] == "ok"


def test_the_data_fingerprint_changes_only_when_pages_change(tmp_path):
    folder = tmp_path / "bars"
    assert lab.data_fingerprint(folder) == lab.data_fingerprint(folder)  # a missing folder is fine
    write_pages(tmp_path, "AAA-D", [daily_row("AAA", date(2026, 12, 1), 10, 11, 9, 10, 1000)])
    before = lab.data_fingerprint(tmp_path / "webull" / "bars")
    assert before == lab.data_fingerprint(tmp_path / "webull" / "bars")
    write_pages(tmp_path, "AAA-D", [daily_row("AAA", date(2026, 12, 2), 10, 11, 9, 10, 1000)])
    assert lab.data_fingerprint(tmp_path / "webull" / "bars") != before


def write_m1(root, symbol, day, *, shift=0, duration=390, omit=(), metadata=None):
    folder = root / "webull" / "bars" / f"{symbol}-M1"
    folder.mkdir(parents=True, exist_ok=True)
    opening = datetime.combine(day, datetime.min.time(), EASTERN) + timedelta(hours=9, minutes=30)
    rows = []
    for minute in range(duration):
        if minute in omit:
            continue
        # Nothing reverses until AFTER the flatten proxy. Its eventual $200 high must not affect grading.
        flatten = minute == duration - 1
        price = 101 if flatten else 100
        rows.append(dict(symbol=symbol, timespan="M1", time=(opening + timedelta(minutes=minute + shift)).isoformat(),
                         open=price, high=200 if flatten else 100, low=price, close=price, volume=100))
    page = {"source": "Webull OpenAPI", "timespan": "M1", "symbol": symbol, "adjustment": "unadjusted",
            "trading_sessions": ["RTH"], "bars": rows, **(metadata or {})}
    (folder / f"{day}.json").write_text(json.dumps(page), encoding="utf-8")


def test_m1_study_requires_real_rth_edges_and_grades_the_actual_closing_minute_open(tmp_path):
    early, holiday, full = date(2026, 11, 27), date(2026, 11, 26), date(2026, 12, 1)
    write_m1(tmp_path, "TEST", early, duration=210, shift=1)
    write_m1(tmp_path, "TEST", full)
    write_m1(tmp_path, "TEST", holiday)
    write_m1(tmp_path, "AMB", full, omit=(389,))
    write_m1(tmp_path, "THIN", full, omit=range(5, 160))
    write_m1(tmp_path, "NOTM1", full, metadata={"timespan": "M5"})
    picks = tuple((s, True) for s in ("TEST", "AMB", "THIN", "NOTM1"))
    days = [lab.DayPicks(day.toordinal(), 10, (), (), picks) for day in (holiday, early, full)]
    result = lab.m1_precision_study(tmp_path / "webull" / "bars", days, holiday.toordinal(), BotConfig(),
                                    lab.SCENARIOS[0], 1.0, lab.Budget(30), 1000, 1)
    coverage = result["coverage"]
    assert coverage["stamp_days"] == {"start": 2, "end": 1}
    assert (coverage["unresolved_edges"], coverage["thin_days"], coverage["rejected_pages"]) == (1, 1, 1)
    assert (result["samples"], result["days"], result["status"], result["promotion_eligible"]) == (2, 2, "insufficient_data", False)
    assert result["recent_pre_flatten_extrema"][-1] == {
        "date": full.isoformat(), "symbol": "TEST", "extreme": "high", "observed_price": 100,
        "first_extreme_bar_start_et": "09:30"}
    for split in ("train", "valid"):
        metrics = result["table"]["1"][split]
        assert metrics["trigger"] == 0 and metrics["ret"] == pytest.approx((101 * .999 / (100 * 1.001) - 1) * 100, abs=.001)


def test_m1_late_entry_uses_fifteen_elapsed_minutes_not_three_or_fifteen_observed_bars():
    minutes = [lab.OPEN_MINUTE + i for i in range(60) if i not in (3, 4)]
    path = [(200.0,) * 4 if m == lab.OPEN_MINUTE + 15 else (100.0,) * 4 for m in minutes]
    sample = lab.M1Day(1, "TEST", True, path, minutes, 100.0)
    assert not lab.simulate_samples([sample], (1.0,), SCENARIO["late_entry"], BotConfig(), starting_cash=150).days
    missing = minutes.index(lab.OPEN_MINUTE + 15)
    del minutes[missing], path[missing]
    assert not lab.simulate_samples([sample], (1.0,), SCENARIO["late_entry"], BotConfig(), starting_cash=1000).days


def test_m1_precision_is_distinct_from_the_promotable_m5_tape(research):
    root, first = research
    days = weekdays(first - timedelta(days=1), 12)
    for day in days:
        write_m1(root, "G00", day)
    report = run(root, first)
    m1 = report["m1_precision"]
    assert 0 < m1["samples"] <= len(days) and m1["advisory_only"] and not m1["promotion_eligible"]
    assert report["peak"]["samples"] == report["data"]["m5"]["samples"] > m1["samples"]
    assert report["peak"]["decision"]["action"] == "candidate" and not report["published"]
    assert "[lab_m1] advisory only" in log_text(root)


def test_m1_bars_cannot_be_substituted_into_a_promotable_m5_folder(tmp_path):
    day = date(2026, 11, 25)
    rows = m5_rows("TEST", day, staircase())
    write_pages(tmp_path, "TEST-M5", [{**row, "timespan": "M1"} for row in rows])
    picks = [lab.DayPicks(day.toordinal(), 10, (), (), (("TEST", True),))]
    result = lab.collect_m5_samples(tmp_path / "webull" / "bars", picks, day.toordinal())
    assert not result["samples"]
