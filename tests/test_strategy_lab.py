"""Fixed stop/close replays, the peak-exit study with gated promotion, resumable runs and the findings contract."""

import json
import os
import re
import shutil
import time
import tracemalloc
from array import array
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from god_help_tradebot import BotConfig
from god_help_tradebot import strategy_lab as lab
from god_help_tradebot.config import LAB_BOUNDS
from peak_scenarios import legacy_peak_config as regular_session_strategy
from god_help_tradebot.research import LAB_FINDINGS_VERSION, lab_parameters
from god_help_tradebot.schedule import EASTERN, get_trading_session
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
        payload = {"bars": page, "source": "Webull OpenAPI",
                   "adjustment": "forward-adjusted" if key.endswith("-D") else "unadjusted"}
        (folder / f"{end_ms}.json").write_text(json.dumps(payload), encoding="utf-8")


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


def stamp_history(root: Path, symbol: str, before: date, shifts=(0,) * 8) -> None:
    dates = weekdays(before - timedelta(days=1), len(shifts))
    for day, shift in zip(dates, shifts):
        edges = [row for row in m5_rows(symbol, day, staircase(), shift) if row["time"][11:16] in
                 ("09:30", "09:35", "15:55", "16:00")]
        write_pages(root, f"{symbol}-M5", edges)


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
    return lab.run_strategy_lab(root, regular_session_strategy(config), now=at(day, hour), log_dir=root / "logs", **options)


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


# --- Daily opening selections -----------------------------------------------------------------------


def pick(long: bool = True, open_: float = 10.0, high: float = 11.0, low: float = 9.5, close: float = 10.5) -> lab.Pick:
    return lab.Pick("TEST", long, "momentum" if long else "fade", 0.5, open_, high, low, close)


def test_borrow_refusals_are_deterministic_and_only_skip_shorts():
    refused = [lab.borrow_denied(f"S{number}", 740_000 + number, 0.30) for number in range(400)]
    assert refused == [lab.borrow_denied(f"S{number}", 740_000 + number, 0.30) for number in range(400)]
    assert 0.2 < sum(refused) / len(refused) < 0.4
    assert not lab.borrow_denied("ANY", 1, 0)
    scenario = lab.Scenario("refused", "", borrow_denied=1.0)
    day = lab.DayPicks(1, 20, (pick(long=False), pick(long=True)), (pick(long=False),), ())
    selected = lab.daily_selections([day], scenario, BotConfig())
    assert selected["main"][1].long and not selected["fallback_all"]


@pytest.mark.parametrize("long", [False, True])
def test_daily_selects_main_then_affordable_fallback_without_using_future_extremes_or_compounding(long):
    costly = pick(long=long, open_=101)
    boundary = pick(long=long, open_=100, high=1000, low=.01, close=.02)._replace(symbol="AT_OPEN")
    backup = pick(long=not long)._replace(symbol="INVERSE")
    days = [lab.DayPicks(1, 10, (costly, boundary), (backup,), ()),
            lab.DayPicks(2, 10, (boundary,), (backup,), ()), lab.DayPicks(3, 10, (costly,), (backup,), ())]
    selected = lab.daily_selections(days, SCENARIO["late_entry"], regular_session_strategy(BotConfig()), starting_cash=100)
    assert selected == {"main": {1: boundary, 2: boundary}, "fallback_needed": {3: backup},
                        "fallback_all": {1: backup, 2: backup, 3: backup}}
    for cash in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="starting cash"):
            lab.daily_selections(days, FLAT, BotConfig(), starting_cash=cash)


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


# --- Loading and the opening selection proxy ---------------------------------------------------------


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
    ordinal = date(2026, 12, 4).toordinal()
    store.by_day[ordinal] = []
    days = lab.build_day_picks(store, config, ordinal + 1)
    selected = lab.daily_selections(days, FLAT, config, starting_cash=100)
    assert selected["main"][ordinal].symbol == selected["fallback_all"][ordinal].symbol == "S6"


# --- Five-minute peak simulation --------------------------------------------------------------------


def bars(*rows: tuple) -> list[tuple[float, float, float, float]]:
    return [tuple(float(value) for value in row) for row in rows]


def m5_sample(symbol, long, path):
    return lab.M5Day(1, symbol, long, path, minutes=tuple(lab.OPEN_MINUTE + 5 * i for i in range(len(path))))


@pytest.mark.parametrize("long", [False, True])
def test_intraday_reversals_never_exit_before_stop_or_timed_close(long):
    path = bars((100, 120, 95, 100), (100, 108, 95, 100)) if long else bars((100, 105, 70, 100), (100, 105, 95, 100))
    assert lab.simulate_exit(path, long, entry=100, stop_fraction=.1, slippage=0, flatten_open=102) == (102, "close")


@pytest.mark.parametrize("long, second, expected", [
    (True, (80, 85, 75, 82), 80), (False, (120, 125, 115, 121), 120)])
def test_intraday_stop_gaps_can_lose_more_than_ten_percent(long, second, expected):
    path = bars((100, 100, 100, 100), second)
    price, kind = lab.simulate_exit(path, long, entry=100, stop_fraction=.1, slippage=0, flatten_open=100)
    assert (price, kind) == (expected, "stop")
    stressed, _ = lab.simulate_exit(path, long, entry=100, stop_fraction=.1, slippage=0, flatten_open=100, gap_through=True)
    assert stressed == (75 if long else 125)


@pytest.mark.parametrize("long, high, low", [(True, 101, 90.05), (False, 109.95, 99)])
def test_stop_triggers_between_raw_and_slippage_adjusted_entry_boundaries(long, high, low):
    sample = m5_sample("TEST", long, bars((100, 100, 100, 100), (100, high, low, 100), (100, 100, 100, 100)))
    trade, = lab.simulate_samples([sample], SCENARIO["baseline"], regular_session_strategy(BotConfig()))
    assert trade.kind == "stop"  # low stays above $90; high stays below $110
    expected = (.90 * .999 - 1) if long else (1 - 1.10 * 1.001)
    assert trade.ret == pytest.approx(expected * 100)
    ceiling = high / 100.1 - 1 if long else 1 - low / 99.9
    assert trade.ceiling == pytest.approx(ceiling * 100)


@pytest.mark.parametrize("timespan", ["M1", "M5"])
@pytest.mark.parametrize("profile", ["momentum", "fallback"])
@pytest.mark.parametrize("long", [False, True])
def test_both_tiers_price_at_open_and_use_only_post_entry_bars_for_stops(timespan, profile, long):
    step = 1 if timespan == "M1" else 5
    minutes = [lab.OPEN_MINUTE + step * i for i in range(4)]
    path = bars((100, 200, 1, 100), (100, 101, 99, 100), (100, 111, 89, 100), (100, 100, 100, 100))
    sample = (lab.M1Day(1, "TEST", long, path, minutes, 100, profile) if timespan == "M1"
              else lab.M5Day(1, "TEST", long, path, profile, tuple(minutes)))
    config = regular_session_strategy(BotConfig(scan_lead_minutes=5, fallback_after_minutes=60))
    trade, = lab.simulate_samples([sample], FLAT, config)
    assert trade.profile == profile and trade.kind == "stop"
    assert trade.ret == pytest.approx(-10)
    assert trade.ceiling == pytest.approx(11)
    for missing in (0, 1):
        altered = sample._replace(bars=path[:missing] + path[missing + 1:], minutes=minutes[:missing] + minutes[missing + 1:])
        assert not lab.simulate_samples([altered], FLAT, config)


@pytest.mark.parametrize("long, qualifying, touch, runaway", [
    (True, 10.04, 10.05, 11), (False, 9.96, 9.95, 9)])
def test_limit_requires_the_next_print_inside_the_price_bound_not_a_wick_or_eventual_return(long, qualifying, touch, runaway):
    def sample(open_):
        return m5_sample("TEST", long, bars((10, 20, 1, 10), (open_, max(10.5, open_), min(9.5, open_), 10),
                                            (10, 10, 10, 10), (10, 10, 10, 10)))

    config = regular_session_strategy(BotConfig())
    trade, = lab.simulate_samples([sample(qualifying)], FLAT, config)
    expected = 10 / qualifying - 1
    assert trade.ret == pytest.approx(100 * (expected if long else -expected))
    assert not lab.simulate_samples([sample(touch), sample(runaway)], FLAT, config)
    assert not lab.simulate_samples([sample(qualifying)], SCENARIO["wide_slippage"], config)
    end = m5_sample("TEST", long, sample(qualifying).bars[:2])
    assert not lab.simulate_samples([end], FLAT, config)  # second open is the timed-exit proxy
    assert not lab.simulate_samples([sample(qualifying)._replace(minutes=())], FLAT, config)


def test_funded_part_of_buffer_can_model_one_share_but_not_a_touch_or_hidden_stop():
    config = regular_session_strategy(BotConfig())
    sample = m5_sample("TEST", True, bars((10,) * 4, (10.01,) * 4, (10.02,) * 4, (10.02,) * 4))
    assert lab._bar_limit(10, True, config, 10.034) == 10.03
    assert lab.simulate_samples([sample], SCENARIO["baseline"], config, starting_cash=10.034)
    assert not lab.simulate_samples([sample], SCENARIO["wide_slippage"], config, starting_cash=10.034)
    assert not lab.simulate_samples([sample], FLAT, config, starting_cash=10.019)
    gap = sample._replace(bars=sample.bars[:2] + sample.bars[3:], minutes=sample.minutes[:2] + sample.minutes[3:])
    assert not lab.simulate_samples([gap], FLAT, config)


def test_old_lab_state_is_archived_and_cannot_publish_peak_parameters(research):
    root, first = research
    old = {"version": 1, "lab_version": 4, "strategy_epoch": lab.STRATEGY_EPOCH,
           "published": {"peak_reversal_percent": .4}, "history": [{"action": "published"}]}
    (root / lab.STATE_FILE).write_text(json.dumps(old), encoding="utf-8")
    report = run(root, first)
    assert report["published"] is None and "current_peak_reversal_percent" not in report
    assert report["peak"]["status"] == "insufficient_evidence" and report["peak"]["action"] == "configured"
    assert report["m5"]["samples"] > 0 and report["main"]["baseline"]["selected_days"] > 0
    findings = json.loads((root / lab.FINDINGS_FILE).read_text())
    assert findings["parameters"] == {} and lab_parameters(findings) == {}
    archived, = (root / "reports").glob("strategy-lab-*-previous-rules.json")
    assert json.loads(archived.read_text())["state"] == old
    before = report["run_key"]
    assert (report["scan_lead_minutes"], report["fallback_after_minutes"]) == (30, 0)
    assert run(root, first, config=BotConfig(fallback_after_minutes=180))["run_key"] == before
    assert "[lab_peak]" in log_text(root)


def test_samples_honor_the_borrow_desk_and_the_late_entry_scenarios():
    config = BotConfig()
    long_day = m5_sample("TEST", True, bars_from(staircase()))
    short_day = long_day._replace(long=False)
    refused = lab.simulate_samples([short_day, long_day], lab.Scenario("r", "", borrow_denied=1.0), config)
    assert len(refused) == 1 and refused[0].long
    delayed = lab.simulate_samples([m5_sample("TEST", True, long_day.bars[:3])], lab.Scenario("d", "", entry_delay_bars=3), config)
    assert delayed == []


def test_intraday_samples_skip_unaffordable_entries_including_slippage_and_late_entries():
    path = bars_from(staircase())
    cheap = m5_sample("AFFORDABLE", True, path)
    costly = m5_sample("TOO_MUCH", True, [tuple(value * 3 for value in row) for row in path])
    config = regular_session_strategy(BotConfig())
    assert [trade.symbol for trade in lab.simulate_samples([costly, cheap], FLAT, config, starting_cash=150)] == ["AFFORDABLE"]
    assert not lab.simulate_samples([cheap], SCENARIO["wide_slippage"], config, starting_cash=100)
    late = lab.Scenario("late", "", entry_delay_bars=10)
    assert not lab.simulate_samples([cheap], late, config, starting_cash=100)


# --- Calibration and promotion gates -----------------------------------------------------------------


def test_every_scenario_gets_its_turn_in_a_week_whether_or_not_the_market_is_open():
    week = [lab.scenario_for(date(2026, 12, 5) + timedelta(days=offset)).name for offset in range(7)]  # a Saturday first
    assert sorted(week) == sorted(scenario.name for scenario in lab.SCENARIOS)
    assert lab.scenario_for(date(2026, 12, 5)) is lab.scenario_for(date(2026, 12, 12))


# --- Peak-exit promotion gates -----------------------------------------------------------------------

GRID = [lab.Candidate(62.0, 3.0), lab.Candidate(56.0, 4.0), lab.Candidate(58.0, 3.5)]
WINNER, TWIN = GRID[1].id, GRID[2].id  # the twin never differs from the configured settings
FIRST_ORDINAL = date(2026, 1, 5).toordinal()
PAIR = {"peak_exit_score": 56.0, "peak_min_run_percent": 4.0}


def peak_rows(effect, days=80, per_day=5):
    """Replays where, per day and price model, `effect` says how many more peaks the winner hits than the
    configured settings (which hit the first symbol only) and how much more it earns per sample."""
    rows = []
    for day in range(days):
        for number in range(per_day):
            record = []
            for model in range(len(lab.MODELS)):
                extra, gain = effect(day, model)
                base, won = int(number < 1), int(number < 1 + extra)
                record.append([0.5, "close", 5.0, base, [0.5, round(0.5 + gain, 4), 0.5], f"{base}{won}{base}", ""])
            rows.append(lab.Row(FIRST_ORDINAL + day, f"S{number}", number % 2 == 0, "momentum", record))
    return rows


def judge(effect, *, m1=None, published=None, **shape):
    return lab.analyze_peak(peak_rows(effect, **shape), m1 or [], GRID, BotConfig(), "key", published)


def clean(day, model):
    return 1, .3


# 80 days: 48 chosen on, then three 8-day folds 48-55, 56-63, 64-71 and the holdout 72-79.
@pytest.mark.parametrize("effect, failed", [
    (lambda day, model: (1, .3) if day < 48 else (0, -.3), ["pareto", "bootstrap", "stress"]),
    (lambda day, model: (0, -.4) if 48 <= day < 56 else (1, .3), ["pareto"]),
    (lambda day, model: (0, -.4) if day >= 72 else (1, .3), ["pareto"]),
    (lambda day, model: (0, -.4) if model == lab.MODEL_OF["wide_slippage"] else (1, .3), ["stress"]),
    (lambda day, model: (4, 1.0) if day in (50, 60) else (1, .3) if day < 48 else (0, 0), ["bootstrap"]),
], ids=["only-while-choosing", "one-bad-fold", "bad-holdout", "stress", "two-lucky-days"])
def test_a_candidate_chosen_on_early_days_must_survive_the_untouched_later_days(effect, failed):
    verdict = judge(effect)
    assert verdict["winner"] == WINNER and verdict["failed"] == failed
    assert verdict["qualified"] is None and verdict["tapes"] == ["M5"]


def test_a_candidate_that_is_better_everywhere_qualifies_on_the_untouched_days():
    verdict = judge(clean)
    assert verdict["status"] == "evaluated" and verdict["qualified"] == WINNER and verdict["failed"] == []
    split = verdict["split"]
    assert (split["selection_days"], split["confirmation_days"], split["confirmation_samples"], split["folds"],
            split["holdout_days"]) == (48, 32, 160, [8, 8, 8], 8)
    shown = verdict["evidences"][WINNER]
    assert (shown["samples"], shown["days"], shown["hit_rate"], shown["baseline_hit_rate"]) == (160, 32, 40.0, 20.0)
    assert shown["mean_return"] - shown["baseline_mean_return"] == pytest.approx(.3)
    assert [row["candidate"] for row in verdict["table"]] == [WINNER, TWIN]


def test_a_candidate_that_only_improves_after_the_choice_is_not_chosen():
    verdict = judge(lambda day, model: (0, 0) if day < 48 else (1, .3))
    assert verdict["winner"] is None and verdict["qualified"] is None and verdict["failed"] == [lab.NO_WINNER]
    assert verdict["table"][0]["selection_return_gain"] == 0 and verdict["table"][0]["confirmation_return_gain"] == .3


@pytest.mark.parametrize("shape", [{"days": 70}, {"per_day": 3}], ids=["days", "samples"])
def test_thin_confirmation_data_never_qualifies(shape):
    verdict = judge(clean, **shape)
    assert verdict["status"] == "insufficient_evidence" and verdict["failed"] == ["evidence"]
    assert verdict["qualified"] is None


@pytest.mark.parametrize("effect, rows, status, tapes, failed", [
    (lambda day, model: (0, -.5), 25, "vetoed", ["M5"], ["m1"]),
    (lambda day, model: (1, .3), 25, "non_inferior", ["M5", "M1"], []),
    (lambda day, model: (0, -.5), 15, "too_thin", ["M5"], []),
], ids=["vetoes", "agrees", "too-thin-to-veto"])
def test_the_one_minute_tape_can_only_veto_and_says_which_tapes_backed_the_candidate(effect, rows, status, tapes, failed):
    verdict = judge(clean, m1=peak_rows(effect, days=rows, per_day=2))
    assert verdict["m1"]["status"] == status and verdict["tapes"] == tapes and verdict["failed"] == failed
    assert (verdict["qualified"] == WINNER) == (not failed)


@pytest.mark.parametrize("effect, published, ok", [
    (clean, WINNER, True), (lambda day, model: (1, .3) if day < 48 else (0, -.3), WINNER, False), (clean, None, None)])
def test_a_published_candidate_is_held_to_the_weaker_non_inferiority_test(effect, published, ok):
    assert judge(effect, published=published)["published_ok"] is ok


def verdict_for(digest, qualified=None, ok=None):
    shown = {"samples": 160, "days": 32, "hit_rate": 40.0, "baseline_hit_rate": 20.0, "mean_return": .8,
             "baseline_mean_return": .5, "hold_hit_rate": 25.0, "tapes": ["M5"]}
    return {"digest": digest, "qualified": qualified, "published_ok": ok, "status": "evaluated", "winner": qualified,
            "failed": [], "split": {"confirmation_samples": 160, "confirmation_days": 32},
            "evidences": {item.id: {**shown, "candidate": item.id} for item in GRID[1:]}}


def test_publication_needs_two_runs_on_new_data_and_withdrawal_two_failing_ones_three_days_apart():
    peak_state, start = lab._fresh_peak("k"), date(2026, 3, 2)

    def advance(fingerprint, verdict, offset=0):
        return lab.advance_peak_state(peak_state, verdict, GRID, fingerprint, start + timedelta(days=offset))

    assert advance("f1", verdict_for("d1", WINNER))[0] == "pending"
    assert advance("f1", verdict_for("d2", WINNER))[0] == "not_counted"  # the same archive
    assert advance("f2", verdict_for("d1", WINNER))[0] == "not_counted"  # the same samples
    assert advance("f3", verdict_for("d3", TWIN))[0] == "pending"  # a different winner starts over
    assert advance("f4", verdict_for("d4", WINNER))[0] == "pending" and peak_state["published"] is None
    action, note = advance("f5", verdict_for("d5", WINNER))
    assert action == "promoted" and peak_state["published"]["id"] == WINNER and peak_state["last_change"] == "2026-03-02"
    assert lab.published_parameters(peak_state["published"]) == PAIR
    assert advance("f6", verdict_for("d6", ok=True), 1)[0] == "held"
    assert "1/2" in advance("f7", verdict_for("d7", ok=False), 2)[1] and peak_state["weak_fails"] == 1
    assert advance("f8", verdict_for("d8", ok=True), 3)[0] == "held" and peak_state["weak_fails"] == 0
    assert advance("f9", verdict_for("d9", ok=False), 4)[0] == "held" and peak_state["published"] is not None
    assert advance("f10", verdict_for("d10", ok=False), 5)[0] == "withdrawn"
    assert peak_state["published"] is None and peak_state["last_change"] == "2026-03-07"
    assert advance("f11", verdict_for("d11", WINNER), 6)[0] == "pending"
    assert "3 days apart" in advance("f12", verdict_for("d12", WINNER), 7)[1] and peak_state["published"] is None
    assert advance("f13", verdict_for("d13", WINNER), 8)[0] == "promoted"
    assert advance("f14", verdict_for("d14", TWIN, True), 9)[0] == "pending"
    action, note = advance("f15", verdict_for("d15", TWIN, True), 12)
    assert action == "promoted" and f"in place of {WINNER}" in note and peak_state["published"]["id"] == TWIN


def test_a_changed_baseline_grid_or_detector_starts_the_promotion_state_over():
    state = {"peak": {**lab._fresh_peak("old"), "published": {"id": WINNER, **PAIR}}}
    assert lab._peak_state(state, "old")["published"]["id"] == WINNER
    assert lab._peak_state(state, "new") == lab._fresh_peak("new") and state["peak"]["published"] is None


MOMENT = datetime(2026, 3, 2, 15, tzinfo=timezone.utc)


@pytest.mark.parametrize("published", [
    None, [], 5, {}, {"peak_exit_score": 56.0}, {"peak_exit_score": 90.0, "peak_min_run_percent": 4.0},
    {"peak_exit_score": 56.0, "peak_min_run_percent": 5.5}, {"peak_exit_score": 49.9, "peak_min_run_percent": 4.0},
    {"peak_exit_score": float("nan"), "peak_min_run_percent": 4.0}, {"peak_exit_score": "56", "peak_min_run_percent": 4.0},
    {"peak_exit_score": 56.0, "peak_min_run_percent": True}, {"peak_exit_score": float("inf"), "peak_min_run_percent": 4.0}])
def test_only_a_complete_pair_inside_the_bounds_is_ever_published(published):
    assert lab.published_parameters(published) == {}
    findings = lab.findings_payload({"history": [], "peak": {"published": published}}, MOMENT, "fp", {})
    assert findings["parameters"] == {} and findings["promoted"] is False and lab_parameters(findings) == {}


@pytest.mark.parametrize("pair", [(62, 3), (50.0, 1.0), (80.0, 5.0), (56.0, 4.0)])
def test_the_published_pair_is_exactly_what_the_monitor_accepts(pair):
    state = {"history": [{"day": "2026-03-02", "scenario": "baseline", "action": "promoted", "note": "n"}],
             "peak": {"published": {"id": "c", "peak_exit_score": pair[0], "peak_min_run_percent": pair[1],
                                    "evidence": {"samples": 160}, "forward": {"status": "passed"}}}}
    findings = lab.findings_payload(state, MOMENT, "fp", {})
    assert lab_parameters(findings) == dict(zip(lab.LAB_PARAMETERS, map(float, pair)))
    assert findings["promoted"] and findings["candidate"] == "c" and findings["evidence"] == {"samples": 160}
    assert findings["version"] == LAB_FINDINGS_VERSION and findings["strategy_epoch"] == lab.STRATEGY_EPOCH
    assert findings["summary"].startswith("2026-03-02 baseline: promoted") and "advisory_only" not in findings


@pytest.mark.parametrize("status", ["waiting", "resuming", "rejected"])
def test_bar_lab_success_is_not_published_without_recorded_forward_confirmation(status):
    state = {"history": [], "peak": {"published": {"id": "c", "peak_exit_score": 56, "peak_min_run_percent": 3,
                                                  "forward": {"status": status}}}}
    findings = lab.findings_payload(state, MOMENT, "fp", {})
    assert findings["parameters"] == {} and not findings["promoted"]
    assert findings["recorded_forward"]["status"] == status


@pytest.mark.parametrize("score, run, size", [(62.0, 3.0, 35), (50.0, 1.0, 12), (80.0, 5.0, 12), (52.0, 4.5, 20), (67.0, 1.2, 28)])
def test_the_grid_stays_within_six_points_and_one_percent_of_the_configured_settings_and_the_bounds(score, run, size):
    grid = lab.candidate_grid(BotConfig(peak_exit_score=score, peak_min_run_percent=run))
    assert grid[0] == lab.Candidate(score, run) and len(grid) == len(set(grid)) == size
    for item in grid:
        assert abs(item.score - score) <= 6 + 1e-9 and abs(item.run - run) <= 1 + 1e-9
        assert LAB_BOUNDS["peak_exit_score"][0] <= item.score <= LAB_BOUNDS["peak_exit_score"][1]
        assert LAB_BOUNDS["peak_min_run_percent"][0] <= item.run <= LAB_BOUNDS["peak_min_run_percent"][1]


def test_evidence_keys_ignore_the_lab_tunables_but_not_the_other_rules_or_the_detector(tmp_path, monkeypatch):
    def keys(name, **settings):
        (tmp_path / name).mkdir()
        report = run(tmp_path / name, date(2026, 12, 7), config=BotConfig(**settings))
        return report["rules_key"], report["study_key"]

    base = keys("base")
    tuned = keys("tuned", peak_exit_score=56.0, peak_min_run_percent=4.0)
    assert tuned[0] == base[0] and tuned[1] != base[1]  # another baseline is another study
    assert keys("reversal", peak_reversal_percent=2.5)[0] != base[0]
    monkeypatch.setattr(lab, "detector_stamp", lambda: "another detector")
    assert keys("detector")[0] != base[0]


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
    stamp_history(tmp_path, "G00", days[0])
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
        stamp_history(tmp_path, symbol, day)
    picks = [lab.DayPicks(day.toordinal(), 11, (), (), tuple(symbols))]
    collected = lab.collect_m5_samples(tmp_path / "webull" / "bars", picks, day.toordinal() - 1, starting_cash=100)
    assert [sample.symbol for sample in collected["samples"]] == ["Z"]


# --- The whole lab on a synthetic archive ------------------------------------------------------------


def test_end_stamped_bars_are_shifted_back_so_the_answer_does_not_change(tmp_path):
    first = first_day_with("baseline", date(2026, 12, 7))
    build_m5(tmp_path, build_daily(tmp_path, first - timedelta(days=1))[-M5_DAYS:], shifts=[5] * SYMBOLS)
    report = run(tmp_path, first)
    info = report["data"]["m5"]
    assert info["stamp_convention"] == "end" and info["stamp_votes"]["end"] > info["stamp_votes"]["start"]
    assert report["m5"]["status"] == "ok" and report["m5"]["samples"] > 0
    assert report["peak"]["samples"] == report["m5"]["samples"]
    assert "END-stamped" in log_text(tmp_path)


def test_stamp_decisions_are_per_symbol_and_never_look_ahead(tmp_path):
    first = first_day_with("baseline", date(2026, 12, 7))
    build_m5(tmp_path, build_daily(tmp_path, first - timedelta(days=1))[-M5_DAYS:], shifts=[0] * 5 + [5] * 5)
    report = run(tmp_path, first)
    info = report["data"]["m5"]
    assert info["stamp_convention"] == "mixed" and report["m5"]["samples"] > 0
    assert all(info["stamp_decisions"][key] > 0 for key in ("start", "end", "insufficient_prior"))
    day = date(2026, 12, 1)
    root = tmp_path / "conflicting"
    stamp_history(root, "A", day, shifts=(0, 5) * 5)
    write_pages(root, "A-M5", m5_rows("A", day, staircase()))
    picks = [lab.DayPicks(day.toordinal(), 10, (), (), (("A", True),))]
    def collect():
        return lab.collect_m5_samples(root / "webull" / "bars", picks, day.toordinal())
    assert not collect()["samples"]
    for after in range(1, 15):
        write_pages(root, "A-M5", m5_rows("A", day + timedelta(days=after), staircase()))
    assert not collect()["samples"]  # subsequent strong start-stamp evidence cannot settle an earlier entry


def test_without_five_minute_history_the_lab_still_replays_daily_bars_and_waits(research):
    root, first = research
    for folder in (root / "webull" / "bars").glob("*-M5"):
        shutil.rmtree(folder)
    report = run(root, first)
    assert report["status"] == "ok"
    for block in (report["main"]["baseline"], *report["fallback"]["baseline"].values()):
        assert block["status"] == "selection_only" and block["trades"] == 0 and block["selected_days"] > 0
        assert "mean_return" not in block
    assert report["m5"]["status"] == "insufficient_data" and report["m5"]["samples"] == 0
    assert json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))["parameters"] == {}


def test_an_empty_archive_waits_for_the_collector_and_says_so(tmp_path):
    report = run(tmp_path, date(2026, 12, 7))
    assert report["status"] == "waiting_for_data"
    assert report["data"]["daily"]["symbols"] == 0
    findings = json.loads((tmp_path / lab.FINDINGS_FILE).read_text(encoding="utf-8"))
    assert findings["parameters"] == {} and "waiting" in findings["summary"]
    assert "[lab_decision] waiting for data" in log_text(tmp_path)


def test_a_second_pass_does_nothing_until_there_is_new_data_and_six_hours_have_passed(research, monkeypatch):
    root, first = research
    one = run(root, first)
    with monkeypatch.context() as m:
        m.setattr(lab, "data_fingerprint", lambda *_: pytest.fail("walked pages inside the minimum interval"))
        assert run(root, first, hour=16)["generated_at"] == one["generated_at"]
        write_pages(root, "G00-D", [daily_row("G00", first, 9, 10, 8, 9, 1000)])
        assert run(root, first, hour=17)["generated_at"] == one["generated_at"]
    assert "no archive walk or replay" in log_text(root)
    newer = run(root, first, hour=22)
    assert newer["fingerprint"] != one["fingerprint"] and newer["evidence_at"] != one["evidence_at"]


def test_rotation_reuses_both_graded_tapes_without_ranking_or_reading_pages(research, monkeypatch):
    root, first = research
    for day in weekdays(first - timedelta(days=1), 12):
        write_m1(root, "G00", day)
    one = run(root, first)
    next_day = first + timedelta(days=1)
    with monkeypatch.context() as m:
        for name in ("_page_rows", "load_daily", "build_day_picks", "collect_m5_samples", "m1_precision_study"):
            m.setattr(lab, name, lambda *_a, **_kw: pytest.fail("unchanged archive was reprocessed"))
        for owner, name in ((lab.M5Tape, "sync"), (lab.M5Tape, "replay"), (lab.PeakStudy, "record"),
                            (lab.PremarketSignals, "prepare")):
            m.setattr(owner, name, lambda *_a, **_kw: pytest.fail("unchanged archive was reprocessed"))
        rotated = run(root, next_day)
    assert rotated["scenario"]["name"] == "wide_slippage" and rotated["evidence_reused"]
    assert rotated["generated_at"] != one["generated_at"] and rotated["evidence_at"] == one["evidence_at"]
    assert rotated["evidence_key"] == one["evidence_key"] and rotated["run_key"] != one["run_key"]
    findings = json.loads((root / lab.FINDINGS_FILE).read_text())
    assert findings["evidence_reused"] and findings["evidence_at"] == one["evidence_at"]
    assert "conditional mean" in findings["summary"] and not findings["parameters"]
    for tape in ("m1_precision", "m5"):
        stress = rotated[tape]["stress"]
        assert stress["trades"] == one[tape]["baseline"]["trades"] > 0
        assert stress["mean_return"] < one[tape]["baseline"]["mean_return"]
    (root / lab.REPORT_FILE).unlink()
    rebuilt = run(root, next_day)
    assert all(rotated[key] == rebuilt[key] for key in ("evidence_key", "m5", "m1_precision", "main", "fallback"))
    assert not rebuilt["evidence_reused"]


def test_unchanged_daily_page_is_regraded_only_when_a_previously_unfinished_day_becomes_eligible(tmp_path):
    monday = date(2026, 12, 7)
    build_daily(tmp_path, monday, sessions=24)
    before = run(tmp_path, monday)
    assert before["next_eligible_day"] == "2026-12-08" and before["data"]["daily"]["last"] == "2026-12-04"
    after = run(tmp_path, monday + timedelta(days=1))
    assert after["data"]["daily"]["last"] == "2026-12-07" and after["next_eligible_day"] is None
    assert not after["evidence_reused"] and before["fingerprint"] == after["fingerprint"]


def test_calendar_correction_invalidates_unchanged_bars_and_changes_the_closing_evidence(research, monkeypatch):
    root, first = research
    monkeypatch.chdir(root)
    day = weekdays(first - timedelta(days=1), 1)[0]
    write_m1(root, "G00", day)
    before = run(root, first)
    # G00 is not necessarily ranked on that day; daily selection evidence must still drop one date.
    (root / "exchange_calendar.json").write_text(json.dumps({"closed_dates": [day.isoformat()]}))
    after = run(root, first, hour=16)
    assert before["fingerprint"] == after["fingerprint"] and before["rules_key"] != after["rules_key"]
    assert after["data"]["daily"]["replayed_days"] + 1 == before["data"]["daily"]["replayed_days"]


def test_intraday_pop_without_an_opening_read_does_not_invent_an_intraday_candidate(tmp_path):
    day = date(2026, 12, 4)
    for i in range(SYMBOLS):
        symbol = f"G{i:02}"
        write_pages(tmp_path, f"{symbol}-D", [daily_row(symbol, d, 10., 20., 2., 10., 1000)
                                              for d in weekdays(day, lab.MIN_PRIOR_ROWS + 1)])
    write_m1(tmp_path, "G00", day)
    write_pages(tmp_path, "G00-M5", m5_rows("G00", day, staircase()))
    report = run(tmp_path, day + timedelta(days=1))
    assert report["data"]["daily"]["replayed_days"] == 1
    assert report["fallback"]["baseline"]["needed_days"]["selected_days"] == 0
    assert report["coverage"]["baseline"] == {"days": 1, "selected_days": 0, "percent": 0.0}
    assert report["main"]["baseline"]["selected_days"] == report["m1_precision"]["candidate_samples"] == 0
    assert report["m5"]["candidate_samples"] == 0
    assert "Later live fresh scans" in report["entry_policy"]


def test_changing_lab_cash_replays_the_archive_without_reusing_other_budget_evidence(research):
    root, first = research
    one = run(root, first)
    assert one["m5"]["samples"] > 0
    two = run(root, first, hour=16, starting_cash=50)
    assert two["run_key"] != one["run_key"]
    assert two["starting_cash"] == 50
    assert two["m5"]["samples"] == 0  # the synthetic M5 entry is $100
    state = json.loads((root / lab.STATE_FILE).read_text(encoding="utf-8"))
    assert state["starting_cash"] == 50 and "candidates" not in state
    assert "simulated starting cash=$50.00" in log_text(root)


def test_an_exhausted_time_budget_publishes_nothing_and_the_next_run_resumes(research):
    root, first = research
    report = run(root, first, budget_seconds=-1.0)
    assert report["status"] == "time_budget_exceeded"
    findings = json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))
    assert findings["parameters"] == {} and lab_parameters(findings) == {}
    assert "time budget exhausted" in log_text(root)
    soon = lab.run_strategy_lab(root, regular_session_strategy(), now=at(first) + timedelta(minutes=2), log_dir=root / "logs")
    assert soon["generated_at"] == report["generated_at"]  # a run that just stopped is not restarted at once
    assert run(root, first, hour=16)["status"] == "ok"


def test_capped_m1_does_not_discard_or_recompute_completed_m5_evidence(research, monkeypatch):
    root, first = research
    for day in weekdays(first - timedelta(days=1), 12):
        write_m1(root, "G00", day)
    monkeypatch.setattr(lab, "M1_STUDY_SECONDS", -1)
    report = run(root, first)
    assert report["status"] == "partial_m1_budget" and report["m5"]["samples"] > 0
    assert report["m1_precision"]["status"] == "time_budget_exceeded"
    assert "peak" not in report and report["published"] is None  # an unfinished study never decides
    monkeypatch.setattr(lab, "M1_STUDY_SECONDS", 90.0)
    recorded = []
    real = lab.PeakStudy.record
    monkeypatch.setattr(lab.PeakStudy, "record", lambda self, sample: recorded.append(type(sample).__name__) or real(self, sample))
    finished = run(root, first, hour=16)
    assert finished["status"] == "ok" and finished["m1_precision"]["status"] == "ok"
    assert recorded and set(recorded) == {"M1Day"}  # the cached M5 replays were not repeated
    assert finished["peak"]["samples"] == finished["m5"]["samples"]


def test_the_data_fingerprint_changes_only_when_pages_change(tmp_path):
    folder = tmp_path / "bars"
    assert lab.data_fingerprint(folder) == lab.data_fingerprint(folder)  # a missing folder is fine
    write_pages(tmp_path, "AAA-D", [daily_row("AAA", date(2026, 12, 1), 10, 11, 9, 10, 1000)])
    before = lab.data_fingerprint(tmp_path / "webull" / "bars")
    assert before == lab.data_fingerprint(tmp_path / "webull" / "bars")
    page, = (tmp_path / "webull" / "bars" / "AAA-D").glob("*.json")
    stamp = page.stat().st_mtime_ns
    page.write_text(page.read_text().replace('"volume": 1000', '"volume": 2000'))
    os.utime(page, ns=(stamp, stamp + 1_000_000_000))
    assert lab.data_fingerprint(tmp_path / "webull" / "bars") != before
    before = lab.data_fingerprint(tmp_path / "webull" / "bars")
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
                                    lab.SCENARIOS[0], lab.Budget(30), 1000)
    coverage = result["coverage"]
    assert coverage["stamp_days"] == {"start": 2, "end": 1}
    assert (coverage["unresolved_edges"], coverage["thin_days"], coverage["rejected_pages"]) == (1, 1, 1)
    assert (result["samples"], result["days"], result["status"], result["promotion_eligible"]) == (2, 2, "ok", False)
    metrics = result["baseline"]
    assert metrics["stop_rate"] == 0 and metrics["mean_return"] == pytest.approx((101 * .999 / (100 * 1.001) - 1) * 100, abs=.001)


def test_missing_or_zero_volume_next_print_is_not_an_entry_even_with_session_coverage(tmp_path):
    day = date(2026, 12, 1)
    write_m1(tmp_path, "TEST", day, omit=(1,))
    rows = m5_rows("TEST", day, staircase())
    next(row for row in rows if "T09:35" in row["time"])["volume"] = 0
    write_pages(tmp_path, "TEST-M5", rows)
    stamp_history(tmp_path, "TEST", day)
    days = [lab.DayPicks(day.toordinal(), 10, (), (), (("TEST", True),))]
    root = tmp_path / "webull" / "bars"
    config = regular_session_strategy(BotConfig())
    result = lab.m1_precision_study(root, days, day.toordinal(), config, FLAT, lab.Budget(30), 1000)
    assert (result["status"], result["candidate_samples"], result["samples"]) == ("no_modeled_entries", 1, 0)
    m5, = lab.collect_m5_samples(root, days, day.toordinal(), config=config)["samples"]
    assert not lab.simulate_samples([m5], FLAT, config)


def test_last_qualifying_print_on_early_close_is_exit_only_in_both_archives(tmp_path):
    day = date(2026, 11, 27)  # 13:00 exchange close
    write_m1(tmp_path, "TEST", day, duration=210)
    write_pages(tmp_path, "TEST-M5", m5_rows("TEST", day, [100.] * 42))
    stamp_history(tmp_path, "TEST", day)
    days = [lab.DayPicks(day.toordinal(), 10, (), (pick(long=False)._replace(profile="fallback"),), (("TEST", False),))]
    root = tmp_path / "webull" / "bars"
    # Price just one interval before flatten. The next open is inside the short limit but too late.
    config = BotConfig(fallback_after_minutes=208)  # 12:58, followed by the M1 exit at 12:59
    m1 = lab.m1_precision_study(root, days, day.toordinal(), config, FLAT, lab.Budget(30), 1000)
    assert (m1["candidate_samples"], m1["samples"]) == (1, 0)
    config = BotConfig(fallback_after_minutes=200)  # 12:50, followed by the M5 exit proxy at 12:55
    m5, = lab.collect_m5_samples(root, days, day.toordinal(), config=config)["samples"]
    assert m5.minutes[-2:] == (12 * 60 + 50, 12 * 60 + 55)
    assert not lab.simulate_samples([m5], FLAT, config)


def test_m1_late_entry_uses_fifteen_elapsed_minutes_not_three_or_fifteen_observed_bars():
    minutes = [lab.OPEN_MINUTE + i for i in range(60) if i not in (3, 4)]
    path = [(200.0,) * 4 if m == lab.OPEN_MINUTE + 15 else (100.0,) * 4 for m in minutes]
    sample = lab.M1Day(1, "TEST", True, path, minutes, 100.0)
    assert not lab.simulate_samples([sample], SCENARIO["late_entry"], BotConfig(), starting_cash=150)
    missing = minutes.index(lab.OPEN_MINUTE + 15)
    del minutes[missing], path[missing]
    assert not lab.simulate_samples([sample], SCENARIO["late_entry"], BotConfig(), starting_cash=1000)


def test_m1_precision_is_distinct_from_the_advisory_m5_tape(research):
    root, first = research
    days = weekdays(first - timedelta(days=1), 12)
    for day in days:
        write_m1(root, "G00", day)
    report = run(root, first)
    m1 = report["m1_precision"]
    assert 0 < m1["samples"] <= len(days) and m1["advisory_only"] and not m1["promotion_eligible"]
    assert report["m5"]["samples"] == report["data"]["m5"]["samples"] > m1["samples"]
    assert report["peak"]["samples"] == report["m5"]["samples"] and report["published"] is None
    assert "[lab_m1] advisory only" in log_text(root)


def test_m1_bars_cannot_be_substituted_into_a_promotable_m5_folder(tmp_path):
    day = date(2026, 11, 25)
    rows = m5_rows("TEST", day, staircase())
    write_pages(tmp_path, "TEST-M5", [{**row, "timespan": "M1"} for row in rows])
    stamp_history(tmp_path, "TEST", day)
    picks = [lab.DayPicks(day.toordinal(), 10, (), (), (("TEST", True),))]
    result = lab.collect_m5_samples(tmp_path / "webull" / "bars", picks, day.toordinal())
    assert not result["samples"]
    write_pages(tmp_path, "TEST-M5", rows)
    root = tmp_path / "webull" / "bars"
    assert lab.collect_m5_samples(root, picks, day.toordinal())["samples"]
    current = max((root / "TEST-M5").glob("*.json"))
    payload = json.loads(current.read_text())
    current.write_text(json.dumps({**payload, "adjustment": "forward-adjusted"}))
    assert not lab.collect_m5_samples(root, picks, day.toordinal())["samples"]


# --- The peak study end to end ------------------------------------------------------------------------


def plant(monkeypatch, planted):
    """A stand-in detector that calls the exact extreme (the best bar to exit on) for ONE grid point and never
    calls a peak for any other, so exactly that candidate is genuinely better than the rest."""
    def first_peak_exit(direction, series, start, cost, params, *, deadline_index, **_):
        window = range(start, deadline_index)
        if (params.exit_score, params.min_run_percent) != planted or not window:
            return None
        if direction == lab.peak.LONG:
            return SimpleNamespace(index=max(window, key=lambda index: series[index].high))
        return SimpleNamespace(index=min(window, key=lambda index: series[index].low))

    monkeypatch.setattr(lab.peak, "analyze_series", lambda *_a, **_k: [])
    monkeypatch.setattr(lab.peak, "first_peak_exit", first_peak_exit)


def append_day(root, day):
    """One more finished session for every synthetic symbol: its daily bar and the M5 staircase."""
    for number in range(SYMBOLS):
        symbol, price = f"G{number:02d}", 6.0 + number
        write_pages(root, f"{symbol}-D", [daily_row(symbol, day, price * 1.03, price * 1.04, price * .99, price, 1_000_000)])
        write_pages(root, f"{symbol}-M5", m5_rows(symbol, day, staircase()))


def findings_of(root):
    return json.loads((root / lab.FINDINGS_FILE).read_text(encoding="utf-8"))


def test_a_planted_candidate_is_published_after_two_new_data_runs_then_withdrawn_when_it_stops_working(research, monkeypatch):
    from god_help_tradebot import recorded_research
    monkeypatch.setattr(recorded_research, "confirm_peak_forward", lambda *args: {"status": "passed"})
    root, first = research
    for name, value in (("MIN_CONFIRM_SAMPLES", 24), ("MIN_CONFIRM_DAYS", 18), ("MIN_STRESS_SAMPLES", 4)):
        monkeypatch.setattr(lab, name, value)  # the small synthetic archive stands in for months of data
    plant(monkeypatch, (56.0, 4.0))
    one = run(root, first)
    assert one["peak"]["status"] == "evaluated" and one["peak"]["qualified"] == WINNER
    assert one["peak"]["action"] == "pending" and findings_of(root)["parameters"] == {}
    assert run(root, first + timedelta(days=1))["evidence_reused"] and findings_of(root)["parameters"] == {}
    append_day(root, date(2026, 12, 14))
    two = run(root, date(2026, 12, 15))
    assert two["peak"]["digest"] != one["peak"]["digest"] and two["peak"]["action"] == "promoted"
    published = findings_of(root)
    assert published["parameters"] == PAIR and lab_parameters(published) == PAIR
    assert published["promoted"] is True and published["candidate"] == WINNER and "advisory_only" not in published
    assert published["version"] == LAB_FINDINGS_VERSION and published["strategy_epoch"] == lab.STRATEGY_EPOCH
    assert published["checked_at"] and published["generated_at"] and published["summary"].startswith("2026-12-15")
    shown = published["evidence"]
    assert shown["candidate"] == WINNER and shown["tapes"] == ["M5"]
    assert shown["hit_rate"] > shown["baseline_hit_rate"] and shown["mean_return"] > shown["baseline_mean_return"]
    assert two["published"]["candidate"] == WINNER and two["published"]["parameters"] == PAIR
    plant(monkeypatch, (62.0, 3.0))  # the market stops rewarding it; the configured settings now call the peak
    append_day(root, date(2026, 12, 15))
    three = run(root, date(2026, 12, 16))
    assert three["peak"]["action"] == "held" and "1/2" in three["peak"]["note"]
    assert findings_of(root)["parameters"] == PAIR
    append_day(root, date(2026, 12, 16))
    four = run(root, date(2026, 12, 17))
    assert four["peak"]["action"] == "withdrawn" and four["published"] is None
    withdrawn = findings_of(root)
    assert withdrawn["parameters"] == {} and lab_parameters(withdrawn) == {} and withdrawn["promoted"] is False


def test_with_the_real_detector_a_thin_synthetic_archive_promotes_nothing_and_says_why(research):
    root, first = research
    report = run(root, first)
    block = report["peak"]
    assert block["status"] == "insufficient_evidence" and block["candidates"] == 35 and block["action"] == "configured"
    assert block["qualified"] is None and report["published"] is None
    assert block["split"]["confirmation_samples"] < lab.MIN_CONFIRM_SAMPLES and block["grader"]["rule"] == "state.peak_allowed_percent"
    findings = findings_of(root)
    assert findings["parameters"] == {} and findings["promoted"] is False and lab_parameters(findings) == {}
    assert {"samples", "days", "hit_rate", "baseline_hit_rate", "mean_return", "baseline_mean_return"} <= set(findings["evidence"])
    assert findings["version"] == LAB_FINDINGS_VERSION and findings["strategy_epoch"] == lab.STRATEGY_EPOCH
    assert "confirmation samples" in findings["summary"] and "configured" in findings["summary"]
    assert report["limits"] == list(lab.LIMITS)
    disclosed = " ".join(report["limits"]).lower()
    for needle in ("no historical news or order book", "confirm_polls", "five-minute", "survivors", "independent ranked samples",
                   "proxy", "state.peak_allowed_percent"):
        assert needle in disclosed
    assert "[lab_peak]" in log_text(root) and "[lab_progress]" in log_text(root)


# --- Resumable, incremental and bounded ---------------------------------------------------------------


def small_archive(root):
    """The ten symbols over 70 daily sessions and 30 five-minute days: a whole lab run replays it in about a second."""
    first = first_day_with("baseline", date(2026, 12, 7))
    build_m5(root, build_daily(root, first - timedelta(days=1), sessions=70)[-30:])
    return first


def ticking(monkeypatch):
    """A budget counted in `check()` calls instead of seconds, so a run stops at the same place on any machine."""
    ticks = {"left": 10 ** 9, "used": 0}

    class Ticking(lab.Budget):
        def check(self):
            if ticks["left"] <= 0:
                raise lab.LabBudgetExceeded(self.stage)
            ticks["left"] -= 1
            ticks["used"] += 1
            super().check()

    monkeypatch.setattr(lab, "Budget", Ticking)
    return ticks


def counted(monkeypatch, owner, name):
    """The arguments of every COMPLETED call to `owner.name` (an interrupted call is not a finished piece of work)."""
    calls, real = [], getattr(owner, name)

    def wrapper(*args, **kwargs):
        result = real(*args, **kwargs)
        calls.append(args)
        return result

    monkeypatch.setattr(owner, name, wrapper)
    return calls


def test_a_run_too_big_for_its_budget_completes_over_resumed_runs_without_redoing_finished_work(tmp_path, monkeypatch):
    work, reference = tmp_path / "work", tmp_path / "reference"
    first = small_archive(work)
    shutil.copytree(work / "webull", reference / "webull")
    ticks = ticking(monkeypatch)
    replays, scans = counted(monkeypatch, lab.PeakStudy, "record"), counted(monkeypatch, lab, "premarket_features")
    whole = run(reference, first)
    needed, replayed, scanned = ticks["used"], len(replays), len(scans)
    assert whole["status"] == "ok" and replayed > 30 and scanned == SYMBOLS
    replays.clear(), scans.clear()
    statuses = []
    for attempt in range(20):
        ticks["left"] = needed * 5 // 8  # about three fifths of the job per run
        report = lab.run_strategy_lab(work, regular_session_strategy(), now=at(first) + timedelta(minutes=10 * attempt), log_dir=work / "logs")
        statuses.append(report["status"])
        if report["status"] not in lab.PARTIAL_STATUSES:
            break
        assert findings_of(work)["parameters"] == {} and "peak" not in report
    assert statuses[-1] == "ok" and 3 <= len(statuses) <= 6, statuses
    assert (len(replays), len(scans)) == (replayed, scanned)  # each symbol was scanned and replayed once overall
    assert all(report[key] == whole[key] for key in ("m5", "main", "fallback", "peak", "evidence_key"))
    assert log_text(work).count("[lab_decision] time budget exhausted during") == len(statuses) - 1


def test_a_damaged_or_stale_cache_costs_time_but_never_changes_the_answer(tmp_path, monkeypatch):
    first = small_archive(tmp_path)
    one = run(tmp_path, first)
    cache = tmp_path / lab.CACHE_DIR
    features = cache / lab.FEATURES_FILE
    features.write_text(features.read_text(encoding="utf-8")[:200], encoding="utf-8")  # cut off mid-write
    stored = cache / lab.M5_FILE
    payload = json.loads(stored.read_text(encoding="utf-8"))
    table = payload["symbols"]
    table["G00"]["cal"] = 7  # wrong shape
    table["G01"]["records"] = {ordinal: [item[0], item[1][:2]] for ordinal, item in table["G01"]["records"].items()}
    table["G02"]["sig"] = "stale"  # the archive changed since
    stored.write_text(json.dumps(payload), encoding="utf-8")
    (tmp_path / lab.REPORT_FILE).unlink()
    replays = counted(monkeypatch, lab.PeakStudy, "record")
    two = run(tmp_path, first)
    assert {call[1].symbol for call in replays} == {"G00", "G01", "G02"}  # the intact symbols came from the cache
    assert all(two[key] == one[key] for key in ("status", "m5", "main", "fallback", "evidence_key"))
    assert two["peak"]["digest"] == one["peak"]["digest"]


def test_a_cache_over_its_size_cap_keeps_the_symbols_that_fit_instead_of_being_refused_whole(tmp_path, monkeypatch):
    first = small_archive(tmp_path)
    one = run(tmp_path, first)
    stored = tmp_path / lab.CACHE_DIR / lab.M5_FILE
    cap = stored.stat().st_size * 6 // 10
    monkeypatch.setattr(lab, "CACHE_MAX_BYTES", cap)  # the table no longer fits, so a load would refuse the file
    replays = counted(monkeypatch, lab.PeakStudy, "record")
    (tmp_path / lab.REPORT_FILE).unlink()
    run(tmp_path, first)  # replays everything, then saves only what fits
    everything = len(replays)
    assert 0 < stored.stat().st_size <= cap
    replays.clear()
    (tmp_path / lab.REPORT_FILE).unlink()
    two = run(tmp_path, first)
    assert 0 < len(replays) < everything  # the part that fit was reused; only the rest was replayed
    assert all(two[key] == one[key] for key in ("status", "m5", "main", "fallback", "evidence_key"))
    assert two["peak"]["digest"] == one["peak"]["digest"]


def test_a_changed_archive_folder_redoes_only_that_symbols_work(tmp_path, monkeypatch):
    first = small_archive(tmp_path)
    replayed = []
    real = lab.PeakStudy.record
    monkeypatch.setattr(lab.PeakStudy, "record", lambda self, sample: replayed.append(sample.symbol) or real(self, sample))
    scans = counted(monkeypatch, lab, "premarket_features")
    one = run(tmp_path, first)
    per_symbol = {symbol: replayed.count(symbol) for symbol in set(replayed)}
    assert len(scans) == SYMBOLS and per_symbol["G03"] > 0
    replayed.clear(), scans.clear()
    page = max((tmp_path / "webull" / "bars" / "G03-M5").glob("*.json"))
    stamp = page.stat().st_mtime_ns
    os.utime(page, ns=(stamp, stamp + 10 ** 9))  # the collector touched one symbol's newest page
    two = run(tmp_path, first, hour=22)
    assert two["fingerprint"] != one["fingerprint"] and not two["evidence_reused"]
    assert replayed == ["G03"] * per_symbol["G03"] and len(scans) == 1 and scans[0][0].name == "G03-M5"
    assert all(two[key] == one[key] for key in ("m5", "main", "fallback")) and two["peak"]["digest"] == one["peak"]["digest"]


def test_no_archive_page_is_parsed_more_than_twice_per_run_however_many_days_and_picks_use_it(tmp_path, monkeypatch):
    first = small_archive(tmp_path)  # the cause of the 600 s runs was a whole archive re-parsed per (day, symbol)
    reads, real = {}, lab._page_rows
    monkeypatch.setattr(lab, "_page_rows", lambda path: reads.__setitem__(path, reads.get(path, 0) + 1) or real(path))
    monkeypatch.setattr(lab.SelectionArchive, "bars", lambda *_a: pytest.fail("a symbol's archive was parsed per day"))
    report = run(tmp_path, first)
    assert report["status"] == "ok" and report["m5"]["samples"] > 40
    assert len(reads) == 40 and max(reads.values()) == 2  # once for the premarket features, once to decode the replayed days


def test_every_stage_reports_progress_and_a_fast_stage_stays_quiet_until_it_ends(tmp_path, monkeypatch):
    lines = []
    quiet = lab.Progress(lambda tag, message, **_: lines.append(f"[{tag}] {message}"), "stage", 3)
    for _ in range(3):
        quiet.step()
    assert not lines
    quiet.finish()
    assert len(lines) == 1 and lines[0].startswith("[lab_progress] stage 3/3 after ")
    monkeypatch.setattr(lab, "PROGRESS_SECONDS", 0)
    first = small_archive(tmp_path)
    run(tmp_path, first)
    stages = {}
    for stage, done, total in re.findall(r"\[lab_progress\] (.+?) (\d+)/(\d+) after", log_text(tmp_path)):
        stages.setdefault(stage, []).append((int(done), int(total)))
    assert list(stages) == ["daily archives", "premarket features", "daily selections", "m5 archives", "m5 replay"]
    for items in stages.values():
        assert items[-1][0] == items[-1][1] and any(done < total for done, total in items)  # mid-stage lines, then the end


def test_a_run_streams_the_archive_instead_of_holding_it_and_stays_far_inside_its_budget(tmp_path):
    first = small_archive(tmp_path)
    size = sum(page.stat().st_size for page in (tmp_path / "webull").rglob("*.json"))
    tracemalloc.start()
    started = time.perf_counter()
    try:
        report = run(tmp_path, first)
        peak_bytes = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert report["status"] == "ok" and report["m5"]["samples"] > 40
    assert peak_bytes < size  # the decoded archive is never held whole (the worker has 384 MB for a 100+ MB archive)
    assert time.perf_counter() - started < lab.BUDGET_SECONDS / 4


# --- What the peak study feeds the detector and how it grades ----------------------------------------


def test_volume_and_the_premarket_warm_up_reach_the_detector_series_on_both_tapes(tmp_path):
    day = date(2026, 11, 25)
    write_pages(tmp_path, "TEST-M5", m5_rows("TEST", day, staircase()))
    stamp_history(tmp_path, "TEST", day)
    picks = [lab.DayPicks(day.toordinal(), 10, (), (), (("TEST", True),))]
    sample, = lab.collect_m5_samples(tmp_path / "webull" / "bars", picks, day.toordinal())["samples"]
    series, warm, _ = lab._peak_series(sample)
    assert warm == 2 and len(series) == warm + 78
    assert [bar.volume for bar in series[:warm]] == [50_000, 200_000]  # the stored pre-open bars warm the indicators
    assert (series[warm].volume, series[-1].volume) == (800_000, 500_000)
    assert series[warm].minute == lab.OPEN_MINUTE + 4  # a bar is stamped with its last minute
    minutes = {lab.OPEN_MINUTE + index: (100.0, 101.0, 99.0, 100.0, 10.0 * (index + 1)) for index in range(5)}
    one_minute, warm, _ = lab._peak_series(lab._m1_sample(lab._pack_day(minutes), 1, "TEST", True, "main"))
    assert warm == 0 and [bar.volume for bar in one_minute[:-1]] == [10, 20, 30, 40]  # the last print is the exit proxy


def test_the_detector_reads_a_sample_once_per_entry_delay_however_many_candidates_judge_it(monkeypatch):
    analyses = counted(monkeypatch, lab.peak, "analyze_series")
    judgements = counted(monkeypatch, lab.peak, "first_peak_exit")
    grid = lab.candidate_grid(BotConfig())
    record = lab.PeakStudy(BotConfig(), grid, 100_000.0).record(m5_sample("TEST", True, bars_from(staircase())))
    assert (len(analyses), len(judgements)) == (len(lab.DELAY_GROUPS), len(lab.DELAY_GROUPS) * len(grid)) == (2, 70)
    assert lab.valid_record(record, len(grid)) and all(item is not None for item in record)


@pytest.mark.parametrize("long", [True, False])
def test_peak_hits_are_graded_by_the_live_loggers_rule_with_the_configured_tolerance(monkeypatch, long):
    plant(monkeypatch, (56.0, 4.0))
    grid, config = [lab.Candidate(62.0, 3.0), lab.Candidate(56.0, 4.0)], BotConfig()
    sample = m5_sample("TEST", long, bars_from(staircase()))
    graded, real = [], lab.bot_state.peak_allowed_percent
    monkeypatch.setattr(lab.bot_state, "peak_allowed_percent", lambda *args: graded.append(args) or real(*args))
    record = lab.PeakStudy(config, grid, 100_000.0).record(sample)[0]
    assert graded
    for extreme, high, low, tolerance, fraction in graded:
        assert extreme == (high if long else low)  # one-sided: how much better price got after the exit
        assert (tolerance, fraction) == (config.peak_review_tolerance_percent, config.peak_review_range_fraction)
    # the configured settings hold to a late close or stop; the planted candidate sells the extreme
    assert record[5] == "01" and record[6] == ("clp-" if long else "slp-")
    assert record[4][1] > record[4][0]
    generous = BotConfig(peak_review_tolerance_percent=5.0, peak_review_range_fraction=0.5)
    # a wider configured band rescues the long's late close; the stopped-out short is still far from its extreme
    assert lab.PeakStudy(generous, grid, 100_000.0).record(sample)[0][5] == ("11" if long else "01")


def premarket_rows(symbol, day, volume, close, *, skip=()):
    """The 66 premarket M5 bars of a session (04:00-09:25); price and volume drift up a little each bar."""
    start = datetime(day.year, day.month, day.day, 4, 0, tzinfo=EASTERN)
    rows = []
    for index in range(66):
        if index not in skip:
            price = close * (1 + index / 1000)
            rows.append({"symbol": symbol, "timespan": "M5", "time": (start + timedelta(minutes=5 * index)).isoformat(),
                         "open": price, "high": price * 1.002, "low": price * .998, "close": price * 1.001,
                         "volume": volume + index})
    return rows


def test_the_cached_premarket_signals_equal_the_selection_archives_even_on_the_edge_cases(tmp_path):
    days = weekdays(date(2026, 12, 8), 10)  # Thanksgiving is in there: closed, so its bars are not history
    gaps = {"X": {}, "Y": {days[7]: (10,)}, "SPY": {}, "QQQ": {days[8]: (3,)}}
    for symbol, missing in gaps.items():
        rows = []
        for index, day in enumerate(days):
            rows += premarket_rows(symbol, day, 1000 * (index + 1) + len(symbol), 50 + index, skip=missing.get(day, ()))
        write_pages(tmp_path, f"{symbol}-M5", rows)
    bars_dir = tmp_path / "webull" / "bars"
    reference = lab.SelectionArchive(bars_dir)
    cached = lab.PremarketSignals(bars_dir, lab.folder_signatures(bars_dir), lab.LabCache(None, "k"))
    seen = set()
    for day in days:
        session = get_trading_session(day)
        for symbol in ("X", "Y") if session is not None else ():
            expected = reference.features(symbol, session.market_open)
            actual = cached.features(symbol, session.market_open)
            assert actual.keys() == expected.keys()
            for key, value in expected.items():
                assert actual[key] == (pytest.approx(value, rel=1e-12) if isinstance(value, float) else value), (symbol, day, key)
            seen |= {(key, expected[key] is not None) for key in
                     ("same_time_relative_volume", "market_relative_strength", "selection_asof")}
    assert len(seen) == 6  # each signal was both present and absent somewhere in the comparison
