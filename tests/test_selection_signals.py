from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from god_help_tradebot import BotConfig
from god_help_tradebot.backtest import _snapshot_from
from god_help_tradebot.config import regular_session_strategy
from god_help_tradebot.patterns import Bar
from god_help_tradebot.recorder import SessionRecorder
from god_help_tradebot.research import write_json
from god_help_tradebot.schedule import EASTERN
from god_help_tradebot.screen import MarketSnapshot, explosive_score, reach_ready, screen_prepop_candidates
from god_help_tradebot.selection_signals import (
    INTERVAL, NO_REACH, REACH_RULES, SELECTION_RULES, LiveSelectionSignals, SelectionArchive, calculate, reach,
    validate, validate_reach, window,
)
from god_help_tradebot.strategy_lab import DayPicks, Pick, _intraday_order, rank_fallback, rank_main


NOW = datetime(2026, 12, 4, 9, 40, tzinfo=EASTERN)


def bars(day=4, *, volume=100, end=9 * 60 + 40, start=9 * 60 + 30, close=101):
    first = NOW.replace(day=day, hour=start // 60, minute=start % 60)
    return [Bar((first + timedelta(minutes=minute - start)).isoformat(), 100, max(101, close),
                min(99, close), close, volume) for minute in range(start, end, 5)]


def snapshot(symbol="TEST", **values):
    return replace(MarketSnapshot(symbol, 10, 3, 500_000, 100_000, 9.99, 10.01, 9.5, 10.5), **values)


def test_completed_matching_windows_no_future_or_full_day_volume():
    history = [row for day in (1, 2, 3) for row in bars(day)]
    current = bars(volume=200, close=103)
    benchmarks = {"SPY": bars(close=101), "QQQ": bars(close=102)}
    result = calculate(history + current, benchmarks, NOW)
    assert result["same_time_relative_volume"] == 2
    assert result["market_relative_strength"] == pytest.approx(1.5)
    assert result["selection_history_days"] == 3
    future = Bar(NOW.isoformat(), 100, 200, 1, 150, 10_000_000)
    assert calculate(history + current + [future], benchmarks, NOW) == result
    assert calculate(history + current, benchmarks, NOW + timedelta(seconds=30)) == result


def test_missing_history_and_benchmark_do_not_invent_neutral_evidence():
    result = calculate(bars(1) + bars(2) + bars(), {"SPY": bars()}, NOW)
    assert result["same_time_relative_volume"] is None
    assert result["market_relative_strength"] is None
    assert result["selection_history_days"] == 2
    assert calculate(bars()[:-1], {"SPY": bars(), "QQQ": bars()}, NOW)["selection_asof"] is None


def test_conflicting_bars_zero_history_and_invalid_numbers_are_not_evidence():
    conflict = replace(bars()[0], volume=999)
    assert calculate(bars() + [conflict], {}, NOW)["selection_asof"] is None
    zero_history = sum((bars(day, volume=0) for day in (1, 2, 3)), [])
    assert calculate(zero_history + bars(), {}, NOW)["same_time_relative_volume"] is None
    assert calculate([replace(row, close=float("nan")) for row in bars()], {}, NOW)["selection_asof"] is None


def test_premarket_window_at_open_and_dst_and_early_close():
    opening = NOW.replace(minute=30)
    assert window(opening) == (NOW.replace(hour=4, minute=0), opening)
    assert window(opening + INTERVAL) == (opening, opening + INTERVAL)
    assert window(datetime(2026, 11, 27, 13, 0, tzinfo=EASTERN)) is None
    autumn = datetime(2026, 11, 2, 9, 40, tzinfo=EASTERN)
    history = []
    for day in (28, 29, 30):
        first = datetime(2026, 10, day, 9, 30, tzinfo=EASTERN)
        history += [Bar((first + i * INTERVAL).isoformat(), 100, 101, 99, 101, 100) for i in range(2)]
    current = [replace(row, time=autumn.replace(minute=30 + i * 5).isoformat()) for i, row in enumerate(bars())]
    assert calculate(history + current, {}, autumn)["same_time_relative_volume"] == 1


def test_bonus_bounded_directional_and_shared_by_main_and_inverse_fallback():
    weak = snapshot("A", same_time_relative_volume=0.5, market_relative_strength=-2)
    strong = snapshot("B", same_time_relative_volume=2, market_relative_strength=2)
    plain = snapshot()
    assert explosive_score(strong) - explosive_score(plain) == pytest.approx(0.1)
    assert explosive_score(weak) - explosive_score(plain) == pytest.approx(-0.1)
    assert explosive_score(replace(strong, same_time_relative_volume=1e9, market_relative_strength=1e9)) == explosive_score(strong)
    assert explosive_score(replace(plain, market_relative_strength=-2), "short") > explosive_score(plain, "short")
    assert rank_main([weak, strong], BotConfig())[0][0].snapshot.symbol == "B"
    assert rank_fallback([weak, strong], BotConfig())[0][1].symbol == "A"
    assert screen_prepop_candidates([weak, strong], BotConfig())[0].snapshot.symbol == "B"
    assert rank_main([replace(strong, average_volume=10_000_000)], BotConfig()) == []


def test_recorder_replay_roundtrip_rejects_stale_future_and_wrong_rules():
    data = calculate(sum((bars(day) for day in (1, 2, 3, 4)), []), {"SPY": bars(), "QQQ": bars()}, NOW)
    original = replace(snapshot(), **data)
    encoded = SessionRecorder._snapshot_to_dict(original)
    assert _snapshot_from(encoded, when=NOW) == original
    for changed in (
        replace(original, selection_asof=(NOW + INTERVAL).isoformat()),
        replace(original, selection_asof=(NOW - INTERVAL).isoformat()),
        replace(original, selection_rules="obsolete"),
        replace(original, same_time_relative_volume=float("inf")),
        replace(original, selection_history_days=1),
    ):
        with pytest.raises(ValueError):
            validate(changed, NOW)
    legacy = SessionRecorder._snapshot_to_dict(snapshot())
    assert _snapshot_from(legacy, when=NOW) == snapshot()


def test_live_collection_bounded_cached_and_permission_failure_visible(caplog):
    calls = []
    def get_bars(symbols, *args, **kwargs):
        calls.append((symbols, kwargs))
        return SimpleNamespace(status_code=403)
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=get_bars))))
    live = LiveSelectionSignals()
    candidates = [snapshot(f"S{i}") for i in range(7)]
    result = live.enrich(broker, candidates, NOW)
    assert len(calls) == 5
    assert all(s.same_time_relative_volume is None for s in result)
    assert "selection_signal_wait" in caplog.text
    live.enrich(broker, candidates, NOW)
    assert len(calls) == 8  # benchmarks were cached, next three candidates advanced
    assert calls[0][1]["end_time"] == int(NOW.timestamp() * 1000) - 1
    assert calls[0][1]["real_time_required"] is True
    live.enrich(broker, candidates, NOW + INTERVAL)
    assert {c[0][0] for c in calls[8:]} >= {"SPY", "QQQ", "S0", "S6"}


def test_rate_limit_propagates_to_existing_loop_backoff():
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=lambda *a, **kw: SimpleNamespace(status_code=429)))))
    with pytest.raises(RuntimeError, match="429"):
        LiveSelectionSignals().enrich(broker, [snapshot()], NOW)


def test_successful_live_collection_matches_replay_and_archive_calculation():
    stock = sum((bars(day, volume=200 if day == 4 else 100, close=103) for day in (1, 2, 3, 4)), [])
    benchmark = bars(close=101)
    def get_bars(symbols, *args, **kwargs):
        rows = stock if symbols[0] == "TEST" else benchmark
        payload = {"result": [{"symbol": symbols[0], "result": [
            dict(time=b.time, open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume) for b in reversed(rows)
        ]}]}
        return SimpleNamespace(status_code=200, json=lambda: payload)
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=get_bars))))
    result, = LiveSelectionSignals().enrich(broker, [snapshot()], NOW)
    # Partial sessions and no premarket bars: reach is measured (rules and cutoff recorded) but nothing qualifies.
    assert result == replace(snapshot(), **calculate(stock, {"SPY": benchmark, "QQQ": benchmark}, NOW),
                             **reach(stock, NOW))
    assert result.reach_rules == REACH_RULES and result.prior_session_range is None and not reach_ready(result)
    assert _snapshot_from(SessionRecorder._snapshot_to_dict(result), when=NOW) == result


def session(day, spread, *, count=77, start=9 * 60 + 30):
    """M5 regular-session bars on 2026-12-`day` whose high/low span `spread` percent of the $10 09:30 open."""
    first = NOW.replace(day=day, hour=start // 60, minute=start % 60)
    return [Bar((first + i * INTERVAL).isoformat(), 10, 10 + spread / 20 if i == 1 else 10,
                10 - spread / 20 if i == 2 else 10, 10, 1000) for i in range(count)]


PREMARKET = [Bar(NOW.replace(hour=3, minute=55).isoformat(), 10, 10, 1, 10, 1),  # before 04:00: not premarket
             Bar(NOW.replace(hour=8, minute=0).isoformat(), 10, 10, 10, 10, 1),
             Bar(NOW.replace(hour=9, minute=25).isoformat(), 12, 13.5, 12, 13.5, 1)]


def test_reach_measures_completed_regular_sessions_and_todays_premarket_only():
    history = session(1, 20) + session(2, 40) + session(3, 30)
    future = [Bar(NOW.replace(hour=9, minute=30).isoformat(), 13.5, 100, 13.5, 50, 1)]
    found = reach(history + PREMARKET + future, NOW)
    assert found["prior_session_range"] == pytest.approx(30)  # median of 20/40/30
    assert found["premarket_range"] == pytest.approx(35)  # 04:00-09:30 high 13.5 / low 10
    assert found["reach_asof"] == NOW.replace(minute=30).isoformat() and found["reach_rules"] == REACH_RULES
    assert reach(history + PREMARKET, NOW.replace(minute=31)) == found  # cutoff stays at the open
    early = reach(history + PREMARKET, NOW.replace(hour=9, minute=2))
    assert early["premarket_range"] == 0 and early["reach_asof"] == NOW.replace(hour=9, minute=0).isoformat()
    short = session(1, 20) + session(2, 40, count=59) + session(3, 30)  # 59 of 77 bars: only two sessions count
    late = session(1, 20) + session(2, 40, start=9 * 60 + 35, count=76) + session(3, 30)  # missing the 09:30 bar
    assert reach(short + PREMARKET, NOW)["prior_session_range"] is None
    assert reach(late + PREMARKET, NOW)["prior_session_range"] is None
    assert reach(session(1, 20) + session(2, 40, count=60) + session(3, 30), NOW)["prior_session_range"] == pytest.approx(30)
    assert reach(history + PREMARKET, NOW.replace(hour=16)) == NO_REACH
    assert reach(history + PREMARKET, NOW.replace(hour=4, minute=4)) == NO_REACH


def test_four_session_reach_uses_true_median_and_ignores_no_trade_extremes():
    history = session(1, 10) + session(2, 15) + session(3, 30) + session(4, 40)
    decision = NOW.replace(day=7)
    premarket = [replace(b, time=datetime.fromisoformat(b.time).replace(day=7).isoformat()) for b in PREMARKET]
    found = reach(history + premarket, decision)
    assert found["prior_session_range"] == pytest.approx(22.5)
    assert not reach_ready(snapshot(**found))
    premarket[-1] = replace(premarket[-1], volume=0)
    assert reach(history + premarket, decision)["premarket_range"] == 0


def test_live_prioritizes_both_main_directions_and_actual_weakest_at_same_cost():
    calls = []
    rows = [vars(b).copy() for b in session(1, 20) + session(2, 40) + session(3, 30) + PREMARKET]
    def get_bars(symbols, category, timespan, **kwargs):
        symbol, = symbols
        calls.append((symbol, category))
        return SimpleNamespace(status_code=200, json=lambda: [
            {"symbol": symbol, "timespan": timespan, "result": rows}])
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=get_bars))))
    candidates = [snapshot(f"BEAR{i}", change_percent=-15, volume=2_000_000, day_low=10) for i in range(3)]
    candidates += [snapshot("COIL", change_percent=1, volume=2_000_000, day_low=10),
                   snapshot("UP", change_percent=7), snapshot("EMPTY", volume=0),
                   snapshot("WEAK", change_percent=-1, volume=50_000, day_high=10)]
    live = LiveSelectionSignals()
    config = regular_session_strategy(BotConfig())
    result = live.enrich(broker, candidates, NOW, config)
    assert calls[:2] == [("SPY", "US_ETF"), ("QQQ", "US_ETF")]
    assert calls[2:] == [("COIL", "US_STOCK"), ("BEAR0", "US_STOCK"), ("WEAK", "US_STOCK")]
    assert {s.symbol for s in result if reach_ready(s)} == {"COIL", "WEAK", "BEAR0"}
    result = live.enrich(broker, candidates, NOW + timedelta(seconds=30), config)
    assert len(calls) == 8 and {s for s, _ in calls[5:]} == {"UP", "BEAR1", "BEAR2"}
    assert {s.symbol for s in result if reach_ready(s)} == {"COIL", "UP", "WEAK", "BEAR0", "BEAR1", "BEAR2"}


@pytest.mark.parametrize("fault", ["partial", "symbol", "timespan", "bar", "missing_volume", "conflict"])
def test_live_and_archive_do_not_relabel_or_invent_m5_evidence(tmp_path, fault):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    rows = [vars(b).copy() for b in session(1, 20) + session(2, 40) + session(3, 30) + PREMARKET]
    group = {"symbol": "TEST", "timespan": "M5", "result": rows}
    if fault == "bar":
        rows[-1]["symbol"] = "OTHER"
    elif fault == "missing_volume":
        for row in rows:
            row.pop("volume")
    elif fault == "conflict":
        rows.append({**rows[-1], "high": 20.0})
    else:
        group[fault] = {"symbol": "WRONG", "timespan": "M1", "partial": True}[fault]
    def get_bars(*args, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {"data": [group]})
    broker = SimpleNamespace(session=SimpleNamespace(data_client=SimpleNamespace(
        market_data=SimpleNamespace(get_batch_history_bar=get_bars))))
    result, = LiveSelectionSignals().enrich(broker, [snapshot()], NOW)
    assert not reach_ready(result)
    collector = WebullHistoryCollector(tmp_path, get_bars)
    later = NOW.replace(hour=12)
    collector.seed(["TEST"], later)
    assert collector.tick(later)["status"] == "retry"
    assert not (tmp_path / "bars").exists()


def test_historical_benchmark_uses_etf_category(tmp_path):
    from god_help_tradebot.webull_history import WebullHistoryCollector

    calls = []
    def get_bars(symbols, category, timespan, **kwargs):
        calls.append((symbols, category))
        return SimpleNamespace(status_code=200, json=lambda: {"result": []})
    collector = WebullHistoryCollector(tmp_path, get_bars)
    collector.seed(["SPY"], NOW)
    assert collector.tick(NOW)["status"] == "exhausted"
    assert calls == [(["SPY"], "US_ETF")]


def test_bounded_history_seeding_includes_both_tiers_before_other_movers():
    from god_help_tradebot.webull_history import SEED_RANKED, WebullHistoryResearch

    cache = [snapshot(f"DROP{i}", change_percent=-15, volume=2_000_000, day_low=10)
             for i in range(SEED_RANKED + 5)]
    cache += [snapshot("BULL"), snapshot("WEAK", volume=50_000, change_percent=-1, day_high=10)]
    loop = SimpleNamespace(config=regular_session_strategy(BotConfig()), _discovery_cache=cache,
                           performance_store=SimpleNamespace(data={"trades": [{"symbol": "OLD"}]}))
    seeds = WebullHistoryResearch.research_symbols(loop)
    assert seeds[:3] == ["BULL", "DROP0", "WEAK"]
    assert len(set(seeds)) == SEED_RANKED + 1 and seeds[-1] == "OLD"


def test_reach_evidence_validation_and_main_gate():
    ready = snapshot(prior_session_range=30.0, premarket_range=40.0,
                     reach_asof=NOW.replace(minute=30).isoformat(), reach_rules=REACH_RULES)
    assert validate_reach(ready, NOW) is ready and reach_ready(ready)
    assert _snapshot_from(SessionRecorder._snapshot_to_dict(ready), when=NOW) == ready
    assert validate_reach(snapshot(), NOW) == snapshot() and not reach_ready(snapshot())
    for changed in (
        replace(ready, reach_rules="obsolete"),
        replace(ready, reach_asof=None),
        replace(ready, premarket_range=float("nan")),
        replace(ready, prior_session_range=-1.0),
        replace(ready, premarket_range=True),
        replace(ready, reach_asof=NOW.replace(day=3, minute=30).isoformat()),  # yesterday's evidence
        replace(ready, reach_asof=NOW.replace(hour=4, minute=0).isoformat()),  # no bar had completed
        replace(ready, reach_asof=NOW.replace(minute=29).isoformat()),  # no M5 cutoff here
    ):
        with pytest.raises(ValueError):
            validate_reach(changed, NOW)
    with pytest.raises(ValueError, match="does not belong"):
        validate_reach(replace(ready, reach_asof=NOW.replace(hour=9, minute=5).isoformat()), NOW.replace(hour=9, minute=2))
    assert reach_ready(replace(ready, prior_session_range=25.0, premarket_range=30.0))
    for missing in (dict(prior_session_range=24.9), dict(premarket_range=29.9), dict(premarket_range=None),
                    dict(prior_session_range=float("inf"))):
        assert not reach_ready(replace(ready, **missing))


def test_archive_backfills_reach_only_for_scans_recorded_before_it_existed(tmp_path):
    rows = session(1, 20) + session(2, 40) + session(3, 30) + PREMARKET
    write_bars(tmp_path, "TEST", rows)
    archive = SelectionArchive(tmp_path)
    assert archive.reach("TEST", NOW) == reach(rows, NOW)
    reach_keys = ("prior_session_range", "premarket_range", "reach_asof", "reach_rules")
    legacy = {k: v for k, v in SessionRecorder._snapshot_to_dict(snapshot()).items() if k not in reach_keys}
    measured = SessionRecorder._snapshot_to_dict(snapshot())  # the live scan recorded "no reach evidence"
    archive.overlay([dict(time=NOW.isoformat(), snapshots=[legacy, measured])])
    assert reach_ready(_snapshot_from(legacy, when=NOW))
    assert measured["reach_rules"] is None and not reach_ready(_snapshot_from(measured, when=NOW))
    assert archive.reach("TEST", NOW.replace(day=3)) == NO_REACH  # only two earlier sessions, no premarket


def write_bars(root, symbol, rows):
    write_json(root / f"{symbol}-M5" / "9999999999999.json", {
        "source": "Webull OpenAPI", "symbol": symbol, "timespan": "M5", "adjustment": "unadjusted",
        "bars": [dict(time=b.time, open=b.open, high=b.high, low=b.low, close=b.close, volume=b.volume) for b in rows],
    })


def test_archive_and_live_calculation_match_and_legacy_overlay_is_causal(tmp_path):
    rows = sum((bars(day) for day in (1, 2, 3, 4)), [])
    for symbol in ("TEST", "SPY", "QQQ"):
        write_bars(tmp_path, symbol, rows)
    archive = SelectionArchive(tmp_path)
    result = archive.enrich(snapshot(), NOW)
    assert result == replace(snapshot(), **calculate(rows, {"SPY": rows, "QQQ": rows}, NOW))
    steps = [dict(time=NOW.isoformat(), snapshots=[SessionRecorder._snapshot_to_dict(snapshot())])]
    assert archive.overlay(steps) == 1
    assert _snapshot_from(steps[0]["snapshots"][0], when=NOW) == result
    assert archive.overlay(steps) == 0
    write_bars(tmp_path, "TEST", [replace(b, volume=1e8) for b in bars(end=10 * 60, start=9 * 60 + 40)])
    later = archive.enrich(snapshot(), NOW)
    assert later == result


def test_intraday_lab_reranks_at_tier_decision_time():
    seen = []
    class Signals:
        def enrich(self, item, when):
            seen.append(when)
            return replace(item, market_relative_strength=2 if item.symbol == "B" else -2)
    snaps = (snapshot("A"), snapshot("B"))
    for fallback in (False, True):
        picks = tuple(Pick(s.symbol, not fallback, "fallback" if fallback else "momentum", 0.5, 10, 11, 9, 10) for s in snaps)
        day = DayPicks(NOW.toordinal(), 2, () if fallback else picks, picks if fallback else (),
                       tuple((s.symbol, not fallback) for s in snaps), snaps)
        ordered = _intraday_order(day, Signals(), BotConfig())
        assert ordered[0][0] == ("A" if fallback else "B")
        assert seen[-1].hour == (10 if fallback else 9) and seen[-1].minute == 30


def test_lab_opening_rosters_use_real_archived_selection_evidence(tmp_path, monkeypatch):
    from god_help_tradebot import strategy_lab as lab

    for symbol in ("A", "B", "SPY", "QQQ"):
        rows = sum((bars(day, start=240, end=570,
                         volume=200 if symbol == "B" and day == 4 else 100,
                         close=103 if symbol == "B" else 101) for day in (1, 2, 3, 4)), [])
        write_bars(tmp_path, symbol, rows)
    snapshots = [snapshot("A"), snapshot("B")]
    monkeypatch.setattr(lab, "MIN_DAY_SYMBOLS", 2)
    monkeypatch.setattr(lab, "day_snapshots", lambda *args: (snapshots, {s.symbol: (10, 11, 9, 10) for s in snapshots}))
    archive = SelectionArchive(tmp_path)
    day, = lab.build_day_picks(SimpleNamespace(by_day={NOW.toordinal(): []}), BotConfig(),
                              NOW.toordinal(), signals=archive)
    assert day.main[0].symbol == "B"
    assert day.fallback[0].symbol == "A"
    assert archive.coverage == {"snapshots": 2, "matched_volume": 2, "market_strength": 2}
