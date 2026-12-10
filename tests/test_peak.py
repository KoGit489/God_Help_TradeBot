from dataclasses import replace

import pytest

from god_help_tradebot import peak
from god_help_tradebot.peak import (
    BookSample, NewsSignal, PeakBar, PeakParams, PeakReading, PeakTracker, evaluate_peak, first_peak_exit,
)
from peak_scenarios import ENTRY_INDEX, ENTRY_PRICE, FIRST_MINUTE
from peak_scenarios import bars_from as _bars, fading_top as _fading_top, mirror as _mirror
from peak_scenarios import momentum as _momentum, rollover as _rollover


def _read(direction, bars, news=None, params=None, **kwargs):
    series = bars[ENTRY_INDEX:]
    favourable = max(bar.high for bar in series) if direction == "long" else min(bar.low for bar in series)
    return evaluate_peak(direction=direction, entry_price=ENTRY_PRICE, extreme=favourable, price=bars[-1].close,
                         bars=bars, news=news, params=params or PeakParams(), **kwargs)


def test_sensitivity_moves_the_threshold_and_arming_within_bounds():
    assert PeakParams().threshold() == 62.0 and PeakParams().arming_percent() == pytest.approx(3.0)
    assert PeakParams(sensitivity=2).threshold() == 56.0  # earlier exits
    assert PeakParams(sensitivity=2).arming_percent() == pytest.approx(2.4)
    assert PeakParams(sensitivity=-4).threshold() == 74.0  # later, pickier exits
    assert PeakParams(sensitivity=-4).arming_percent() == pytest.approx(4.2)
    assert PeakParams(exit_score=85, sensitivity=-4).threshold() == 85.0
    assert PeakParams(exit_score=45, sensitivity=4).threshold() == 45.0
    assert PeakParams(sensitivity=9).threshold() == PeakParams(sensitivity=4).threshold() == 50.0
    assert PeakParams(min_run_percent=0.2).arming_percent() == 0.3


def test_a_healthy_momentum_run_is_ridden_not_sold():
    bars = _momentum()
    assert first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams()) is None
    reading = _read("long", bars)
    assert reading.armed and not reading.abstained and reading.breadth == 0 and not reading.signal
    assert reading.threshold >= 72.0  # a healthy run raises the bar


def test_fading_volume_while_price_still_climbs_is_a_warning_and_not_an_exit_by_itself():
    bars = _fading_top()
    assert first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams()) is None
    reading = _read("long", bars)
    assert reading.signals["volume"] >= peak.BREADTH_STRENGTH
    assert reading.breadth < peak.MIN_BREADTH and not reading.signal
    assert "volume fading at the highs" in reading.reasons


def test_the_first_rollover_bars_exit_close_to_the_high_with_several_signals_agreeing():
    bars = _rollover(_fading_top())
    apex = max(range(len(bars)), key=lambda i: bars[i].high)
    exit_ = first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams())
    assert exit_ is not None and apex < exit_.index <= apex + 2
    assert exit_.price == bars[exit_.index + 1].open  # the signal is read at a close and filled at the next open
    assert exit_.price >= 0.985 * bars[apex].high
    reading = exit_.reading
    assert reading.signal and reading.breadth >= peak.MIN_BREADTH
    assert "volume fading at the highs" in reading.reasons
    assert reading.summary().startswith(f"score={reading.score:.1f}/{reading.threshold:.1f} breadth={reading.breadth}")


def test_short_is_the_exact_mirror_of_long():
    long_bars = _rollover(_fading_top())
    short_bars = [_mirror(bar) for bar in long_bars]
    long_exit = first_peak_exit("long", long_bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams())
    short_exit = first_peak_exit("short", short_bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams())
    assert short_exit.index == long_exit.index
    assert short_exit.price == pytest.approx(2 * ENTRY_PRICE - long_exit.price)
    assert short_exit.reading.score == pytest.approx(long_exit.reading.score)
    assert short_exit.reading.breadth == long_exit.reading.breadth
    # A short ridden down on healthy momentum is not sold either.
    assert first_peak_exit("short", [_mirror(bar) for bar in _momentum()], ENTRY_INDEX, ENTRY_PRICE, PeakParams()) is None


def test_book_mirrors_for_shorts_and_offers_outweighing_bids_adds_the_flow_signal():
    bars = _fading_top()
    price = bars[-1].close
    balanced = [BookSample(price - 0.01, price, 500, 500)] * 6
    offers = [BookSample(price - 0.01, price, 200, 1800)] * 6
    base, heavy = _read("long", bars, book=balanced), _read("long", bars, book=offers)
    assert base.signals["flow"] == 0.0 and heavy.signals["flow"] == 1.0
    assert heavy.score > base.score and "offers outweigh bids" in heavy.reasons
    # For a short the same pressure is bids outweighing offers, on mirrored bars.
    mirrored = [_mirror(bar) for bar in bars]
    mirrored_price = mirrored[-1].close
    bids = [BookSample(mirrored_price - 0.01, mirrored_price, 1800, 200)] * 6
    assert _read("short", mirrored, book=bids).signals["flow"] == 1.0


def test_flow_needs_enough_book_samples_unless_a_fresh_tape_reading_exists():
    bars = _fading_top()
    price = bars[-1].close
    thin = [BookSample(price - 0.01, price, 200, 1800)] * 2
    assert "flow" not in _read("long", bars, book=thin).signals
    assert _read("long", bars, tape_buy_share=0.2).signals["flow"] == 1.0
    assert _read("long", bars, tape_buy_share=0.6).signals["flow"] == 0.0


def test_small_runs_are_unarmed_and_missing_bars_make_the_detector_abstain():
    unarmed = evaluate_peak(direction="long", entry_price=10.0, extreme=10.1, price=10.1, bars=_momentum())
    assert not unarmed.armed and not unarmed.signal and unarmed.summary().startswith("not armed")
    quote_only = evaluate_peak(direction="long", entry_price=10.0, extreme=10.8, price=10.5)
    assert quote_only.armed and quote_only.abstained and not quote_only.signal
    assert quote_only.summary().startswith("abstain (too little data)")


@pytest.mark.parametrize("kwargs", [
    {"price": float("nan")}, {"price": 0.0}, {"entry_price": -1.0}, {"extreme": float("inf")},
])
def test_unusable_numbers_never_arm_the_detector(kwargs):
    values = {"direction": "long", "entry_price": 10.0, "extreme": 10.8, "price": 10.5, "bars": _fading_top()}
    values.update(kwargs)
    reading = evaluate_peak(**values)
    assert not reading.armed and not reading.signal


def test_inverted_bars_and_unknown_directions_are_rejected_safely():
    bars = _fading_top()
    bars[30] = replace(bars[30], low=bars[30].high + 1)
    assert not _read("long", bars).armed
    with pytest.raises(ValueError):
        evaluate_peak(direction="sideways", entry_price=10.0, extreme=11.0, price=10.5)
    with pytest.raises(ValueError):
        PeakTracker("up", 10.0, FIRST_MINUTE)


def test_news_amplifies_and_never_initiates():
    quiet = _momentum()
    for pressure in (1.0, -1.0):
        reading = _read("long", quiet, news=NewsSignal(pressure, 1.0, ("headline",)))
        assert reading.news_points == 0.0 and not reading.signal  # no technical evidence to amplify

    near_miss = _rollover(_fading_top())[:40]
    params = PeakParams(exit_score=65)
    plain = _read("long", near_miss, params=params)
    assert plain.breadth >= peak.MIN_BREADTH and not plain.signal and plain.score < plain.threshold
    adverse = _read("long", near_miss, news=NewsSignal(1.0, 1.0, ("offering announced", "downgrade")), params=params)
    assert adverse.news_points == pytest.approx(peak.NEWS_ADVERSE_POINTS) and adverse.signal
    assert "news: offering announced" in adverse.reasons
    supportive = _read("long", near_miss, news=NewsSignal(-1.0, 1.0, ("upgrade",)), params=params)
    assert supportive.news_points == pytest.approx(-peak.NEWS_SUPPORT_POINTS) and not supportive.signal
    assert supportive.score < plain.score
    stale = _read("long", near_miss, news=NewsSignal(1.0, 0.5), params=params)
    assert stale.news_points == pytest.approx(0.5 * peak.NEWS_ADVERSE_POINTS)
    assert _read("long", near_miss, news=NewsSignal(1.0, 1.0), params=PeakParams(news_weight=0.0)).news_points == 0.0
    assert _read("long", near_miss, news=NewsSignal(1.0, 1.0),
                 params=PeakParams(news_weight=9.0)).news_points == pytest.approx(1.5 * peak.NEWS_ADVERSE_POINTS)
    assert _read("long", near_miss, news=NewsSignal(float("nan"), 1.0), params=params).news_points == 0.0


def test_news_cannot_clear_the_breadth_requirement():
    bars = _fading_top()  # volume + decel only: breadth 2
    reading = _read("long", bars, news=NewsSignal(1.0, 1.0, ("headline",)))
    assert reading.breadth < peak.MIN_BREADTH and reading.news_points > 0 and not reading.signal


def test_the_closing_minutes_relax_the_required_score_gradually():
    bars = _rollover(_fading_top())[:39]
    analysis = peak.analyze_series("long", bars + [bars[-1]], ENTRY_INDEX, ENTRY_PRICE)[-1]
    assert analysis.health == 0
    assert peak.judge_peak(analysis, PeakParams(), minutes_to_close=45).threshold == 62.0
    assert peak.judge_peak(analysis, PeakParams(), minutes_to_close=15).threshold == 59.0
    assert peak.judge_peak(analysis, PeakParams(), minutes_to_close=0).threshold == 56.0
    assert peak.judge_peak(analysis, PeakParams(), minutes_to_close=-5).threshold == 56.0


def test_sensitivity_exits_no_later_and_a_higher_bar_exits_no_earlier():
    bars = _rollover(_fading_top(), count=8)
    default = first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams())
    eager = first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams(sensitivity=4))
    picky = first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams(exit_score=85, sensitivity=-4))
    assert default is not None and eager is not None and eager.index <= default.index
    assert picky is None or picky.index >= default.index


def test_first_peak_exit_gives_the_same_answer_from_precomputed_analyses():
    bars = _rollover(_fading_top(), count=6)
    params = PeakParams()
    analyses = peak.analyze_series("long", bars, ENTRY_INDEX, ENTRY_PRICE, arm_floor_percent=0.3)
    assert first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, params, analyses=analyses) == first_peak_exit(
        "long", bars, ENTRY_INDEX, ENTRY_PRICE, params)
    stricter = PeakParams(min_run_percent=9.0)  # the run is only ~7%, so the arming floor must still apply
    assert first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, stricter, analyses=analyses) is None


def test_the_deadline_bar_and_a_bad_entry_index_end_the_replay():
    bars = _rollover(_fading_top())
    exit_ = first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams())
    assert first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams(), deadline_index=exit_.index) is None
    again = first_peak_exit("long", bars, ENTRY_INDEX, ENTRY_PRICE, PeakParams(), deadline_index=exit_.index + 1)
    assert again is not None and again.index == exit_.index
    assert len(peak.analyze_series("long", bars, ENTRY_INDEX, ENTRY_PRICE, deadline_index=30)) == 10
    assert peak.analyze_series("long", bars, len(bars), ENTRY_PRICE) == []
    assert first_peak_exit("long", bars, -1, ENTRY_PRICE, PeakParams()) is None


def test_tracker_remembers_the_favourable_extreme_and_when_it_happened():
    long_tracker = PeakTracker("long", 10.0, FIRST_MINUTE + 20)
    assert long_tracker.extreme == 10.0 and long_tracker.extreme_minute is None
    long_tracker.observe(10.5, minute=FIRST_MINUTE + 30)
    long_tracker.observe(10.4, minute=FIRST_MINUTE + 31)
    assert (long_tracker.extreme, long_tracker.extreme_minute) == (10.5, FIRST_MINUTE + 30)
    early = PeakBar(FIRST_MINUTE + 19, 10, 99.0, 10, 10, 1000)  # before the entry: never counts
    later = PeakBar(FIRST_MINUTE + 32, 10.4, 10.6, 10.3, 10.5, 1000)
    long_tracker.observe(10.45, [early, later], minute=FIRST_MINUTE + 33)
    assert (long_tracker.extreme, long_tracker.extreme_minute) == (10.6, FIRST_MINUTE + 32)
    for junk in (float("nan"), -1.0, 0.0, float("inf")):
        long_tracker.observe(junk, minute=FIRST_MINUTE + 40)
    assert long_tracker.extreme == 10.6

    short_tracker = PeakTracker("short", 10.0, FIRST_MINUTE + 20)
    short_tracker.observe(9.6, [PeakBar(FIRST_MINUTE + 21, 10, 10, 9.7, 9.8, 1000)], minute=FIRST_MINUTE + 22)
    short_tracker.observe(9.9, minute=FIRST_MINUTE + 23)
    assert (short_tracker.extreme, short_tracker.extreme_minute) == (9.6, FIRST_MINUTE + 22)


def test_tracker_needs_confirmation_unless_the_reading_is_decisive():
    params = PeakParams(confirm_polls=2)
    tracker = PeakTracker("long", 10.0, FIRST_MINUTE)
    assert not tracker.exit_ready(params)  # nothing read yet
    signal = PeakReading("long", True, False, 70.0, 70.0, 62.0, 4, signal=True)
    tracker.reading, tracker.consecutive = signal, 1
    assert not tracker.exit_ready(params)
    tracker.consecutive = 2
    assert tracker.exit_ready(params)
    tracker.consecutive = 1
    assert tracker.exit_ready(PeakParams(confirm_polls=1)) and tracker.exit_ready(PeakParams(confirm_polls=0))
    tracker.reading, tracker.consecutive = replace(signal, decisive=True), 1
    assert tracker.exit_ready(params)  # decisive: no second poll
    tracker.reading = replace(signal, signal=False, decisive=False)
    tracker.consecutive = 5
    assert not tracker.exit_ready(params)


def test_tracker_update_counts_consecutive_signalling_polls_and_resets_on_a_quiet_one():
    bars = _rollover(_fading_top())
    params = PeakParams(confirm_polls=2)
    tracker = PeakTracker("long", ENTRY_PRICE, bars[ENTRY_INDEX].minute)
    quiet = tracker.update(price=bars[30].close, bars=bars[:31], params=params, minute=bars[30].minute + 1)
    assert not quiet.signal and tracker.consecutive == 0 and not tracker.exit_ready(params)
    window = bars[:39]  # the first rollover bar has closed
    first = tracker.update(price=window[-1].close, bars=window, params=params, minute=window[-1].minute + 1)
    assert first.signal and tracker.consecutive == 1 and (first.decisive or not tracker.exit_ready(params))
    second = tracker.update(price=window[-1].close, bars=window, params=params, minute=window[-1].minute + 1)
    assert second.signal and tracker.consecutive == 2 and tracker.exit_ready(params)
    assert tracker.best_score >= second.score and tracker.extreme == max(bar.high for bar in window[ENTRY_INDEX:])
    calm = tracker.update(price=bars[30].close, bars=bars[:31], params=params, minute=bars[30].minute + 1)
    assert not calm.signal and tracker.consecutive == 0


def test_vwap_since_weights_typical_prices_by_volume_and_honours_the_session_start():
    bars = [PeakBar(1, 10, 12, 8, 10, 100.0), PeakBar(2, 10, 11, 10, 11, 300.0), PeakBar(3, 11, 11, 11, 11, 0.0)]
    assert peak.vwap_since(bars, None) == pytest.approx((10.0 * 100 + (11 + 10 + 11) / 3 * 300) / 400)
    assert peak.vwap_since(bars, 2) == pytest.approx((11 + 10 + 11) / 3)
    assert peak.vwap_since(bars, 3) is None and peak.vwap_since([], None) is None
