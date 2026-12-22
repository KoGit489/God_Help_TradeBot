"""Synthetic dated study frames. No broker access or changes to sealed finalist observations."""
from dataclasses import replace
from datetime import date, timedelta, timezone
from hashlib import sha256
import json

import pytest
import recorded_days as rd
from test_ranking_runtime import fallbacks, opening
from test_signal_fit import _data
from test_finalists import FIRST
from god_help_tradebot import adaptive_capture as ac, adaptive_coverage as coverage, market_context
from god_help_tradebot.alternative_capture import AlternativeTape
from god_help_tradebot.broker import WebullSessionConfig
from god_help_tradebot.schedule import get_trading_session
from god_help_tradebot.capture_health import gap_path


DAY = date.fromisoformat(FIRST[0])
SESSION = get_trading_session(DAY)
MAIN = SESSION.market_open
FALL = MAIN + timedelta(minutes=30)


def _frame(when, symbol="ABC", price=10., **kwargs):
    return dict(time=when.isoformat(), quotes=[rd.quote_row(symbol, price, when)], **kwargs)


def _primary(root, tier="fallback", short=False):
    slate = _data(root, tier, FIRST[:1])
    first = next(x for x in slate if x["side"] == ("short" if short else "long"))
    return root/"data", first["symbol"], FALL + timedelta(seconds=2) if tier == "fallback" else MAIN + timedelta(seconds=17)


def _recover(data, tier="fallback"):
    return coverage.recover(data, DAY.isoformat(), tier)


@pytest.mark.parametrize("tier", ["main", "fallback"])
@pytest.mark.parametrize("side", ["long", "short"])
def test_partial_coverage_supplies_only_individual_training_inputs(tmp_path, tier, side):
    data, symbol, start = _primary(tmp_path, tier, side == "short")
    entry = _frame(start, symbol)
    if side == "short":
        entry["borrow"] = {symbol: dict(shortable=True, asof=start.isoformat(), source="test_locate")}
    exit_ = _frame(start + timedelta(seconds=5), symbol, 14 if side == "long" else 6)
    path = rd.write_lines(data, DAY, [entry, exit_])
    original = path.read_bytes()
    report = _recover(data, tier)
    assert report["status"] == "audited"
    assert report["coverage"]["measured"] == 1 and report["coverage"]["offered"] == 6
    buckets = list(report["coverage"]["quality_outcomes"][side].values())
    assert sum(c["nominated"] for c in buckets) == 3
    assert sum(c["target"] for c in buckets) == sum(c["positive"] for c in buckets) == 1
    assert sum(c["unmeasured"] for c in buckets) == 2
    assert "assessment" not in report["rows"][0]
    assert report["coverage"]["by_direction"][side]["first_three"]["missing_rate"] == pytest.approx(2/3)
    assert not report["promotion_eligible"]
    result, = report["rows"]
    assert result["symbol"] == symbol and result["side"] == side and result["tier"] == tier
    assert result["outcome"] == "target" and result["net_return"] > 0
    assert result["auxiliary"] and not result["promotion_eligible"]
    assert result["day"] == result["available_day"] == DAY.isoformat()
    assert _recover(data, tier) == report and path.read_bytes() == original
    assert not (data / "learning").exists()


@pytest.mark.parametrize("defect", ["missing", "stale", "future", "expired", "later", "denied", "fabricated"])
def test_no_inferred_borrow_from_short_evidence_or_prices(tmp_path, defect):
    data, symbol, start = _primary(tmp_path, short=True)
    enter, leave = _frame(start, symbol), _frame(start + timedelta(seconds=8), symbol, 9)
    borrow = dict(shortable=True, asof=start.isoformat(), source="test")
    if defect == "expired":
        borrow["expires_at"] = start.isoformat()
    elif defect == "stale":
        borrow["asof"] = (start - timedelta(hours=30)).isoformat()
    elif defect == "future":
        borrow["available_at"] = (start + timedelta(seconds=1)).isoformat()
    elif defect == "denied":
        borrow["shortable"] = False
    elif defect == "fabricated":
        borrow["synthetic"] = True
    if defect != "missing":
        (leave if defect == "later" else enter)["borrow"] = {symbol: borrow}
    rd.write_lines(data, DAY, [enter, leave])
    assert not _recover(data)["rows"]


@pytest.mark.parametrize("kind", ["crossed", "missing_size", "delayed", "future", "synthetic", "unverified",
                                  "path_gap", "conflict", "truncated", "impaired", "late_available", "bars"])
def test_no_invalid_books_can_authorize_partial_rows(tmp_path, kind):
    data, symbol, start = _primary(tmp_path)
    enter, leave = _frame(start, symbol), _frame(start + timedelta(seconds=31 if kind == "path_gap" else 5), symbol, 11)
    book = enter["quotes"][0]
    frames = [enter, leave]
    if kind == "crossed":
        book["ask"] = 9
    elif kind == "missing_size":
        book.pop("bid_volume")
    elif kind == "delayed":
        enter["delayed"] = True
    elif kind == "future":
        book["asof"] = leave["time"]
    elif kind == "late_available":
        enter["available_at"] = leave["time"]
    elif kind == "synthetic":
        book["synthetic"] = True
    elif kind == "unverified":
        enter["inferred"] = True
    elif kind == "conflict":
        frames.insert(1, _frame(start, symbol, 10.01))
    elif kind == "bars":
        enter["quotes"] = [dict(symbol=symbol, open=10, low=9, high=11, close=10, asof=start.isoformat())]
    elif kind == "impaired":
        p = gap_path(data, DAY)
        p.parent.mkdir(parents=True)
        p.write_text("{}\n")
    path = rd.write_lines(data, DAY, frames)
    if kind == "truncated":
        with path.open("a") as f:
            f.write("{")
    assert not _recover(data)["rows"]


def test_receive_clock_jitter_and_cross_feed_duplicate_handling(tmp_path):
    data, symbol, start = _primary(tmp_path)
    enter = _frame(start.astimezone(timezone.utc), symbol)
    exit_ = _frame(start+timedelta(seconds=2), symbol, 9)
    rd.write_lines(data, DAY, [exit_, enter])
    rd.write_lines(data/"learning", DAY, [dict(enter, rules=ac.RULES, source=ac.SOURCES[0], event="book",
                                             promotion_eligible=False, saved_at=enter["time"])])
    report = _recover(data)
    assert report["coverage"]["counts"]["duplicate_book"] == report["coverage"]["counts"]["reordered"] == 1
    assert len(report["rows"]) == 1 and report["rows"][0]["outcome"] == "stop"
    assert coverage.recover(data, DAY.isoformat(), "fallback", deadline=0)["status"] == "processing"
    assert coverage.recover(data, "../untrusted", "fallback")["status"] == "invalid"


def test_approved_supplement_can_recover_a_book_but_never_a_borrow_or_an_earlier_day(tmp_path):
    data, symbol, start = _primary(tmp_path)
    short = next(p["symbol"] for p in json.loads((data/"fallback"/f"{DAY}.jsonl").read_text())["picks"]
                 if p["side"] == "short")
    enter = _frame(start, symbol)
    enter["quotes"].append(rd.quote_row(short, 10., start))
    rd.write_lines(data, DAY, [enter])
    stop = start + timedelta(seconds=29)
    extra = _frame(stop, symbol, 9., available_at=stop.isoformat(), promotion_eligible=False,
                   source="independent_verified_feed")
    extra["quotes"].append(rd.quote_row(short, 10.5, stop))
    extra["borrow"] = {short: dict(shortable=True, asof=start.isoformat(), source="supplement")}
    path = rd.write_lines(data/"supplemental", DAY, [extra])
    assert _recover(data)["status"] == "invalid"
    profile = dict(day=DAY.isoformat(), source=extra["source"], available_day=FIRST[1],
                   authorized_for_research=True, sha256=sha256(path.read_bytes()).hexdigest())
    path.with_suffix(".json").write_text(json.dumps(profile))
    result, = _recover(data)["rows"]
    assert result["symbol"] == symbol and result["outcome"] == "stop" and result["available_day"] == FIRST[1]
    path.write_text(path.read_text().replace("9.0", "11.0") + "\n")
    assert _recover(data)["status"] == "invalid"


def test_balanced_coverage_and_diversity_are_frozen_before_availability(tmp_path):
    sample = fallbacks("long")[0]
    picks = [replace(sample, snapshot=replace(sample.snapshot, symbol=f"L{i}")) for i in range(20)]
    picks[-1] = replace(picks[-1], strategy="breakout")
    picks += fallbacks("short")
    journal = ac.Journal(tmp_path, SESSION)
    journal.nominate(FALL, FALL, "fallback", picks, None)
    chosen = journal.lanes["fallback", "long"]
    assert len(chosen) == ac.PER_SIDE and [r["rank"] for r in chosen[:4]] == [1, 2, 3, 20]
    assert len(journal.lanes["fallback", "short"]) == 3
    journal = ac.Journal(tmp_path, SESSION)
    journal.nominate(FALL, FALL, "fallback", picks[::-1], None)
    assert journal.lanes["fallback", "long"] == chosen
    journal.nominate(MAIN, MAIN, "main", [*opening("long").values(), *opening("short").values()], None)
    assert len(journal.lanes["main", "short"]) == len(journal.lanes["main", "long"]) == 4
    assert not (tmp_path/f"{DAY}.jsonl").exists()


def test_live_missing_book_retry_salvages_verified_ring_without_blocking(tmp_path):
    journal = ac.Journal(tmp_path, SESSION)
    tape = AlternativeTape(SESSION)
    sample = fallbacks("long")[0]
    picks = [replace(sample, snapshot=replace(sample.snapshot, symbol=f"L{i}")) for i in range(6)]
    context = market_context.build([p.snapshot for p in picks], FALL - timedelta(seconds=1))
    journal.nominate(FALL, FALL, "fallback", picks, context)
    journal.tick(tape, FALL, {})
    assert journal.retries == 6 and journal.recovered == 0
    tape.lock.acquire()
    try:
        journal.tick(tape, FALL + timedelta(seconds=1), {})
    finally:
        tape.lock.release()
    for step, price in ((2, 10.), (9, 10.6)):
        now = FALL + timedelta(seconds=step)
        tape.add(rd.quote_row("L5", price, now), now, ac.SOURCES[0])
        journal.tick(tape, now, {"L5": FALL + timedelta(seconds=45)})
    assert journal.recovered == 1 and len(tape.recent["L5"]) == 2
    status = [json.loads(line) for line in journal.path.read_text().splitlines()]
    forecast = next(r for r in status if r["event"] == "coverage")
    assert forecast["lanes"]["fallback_long"]["at_risk"] == 6
    result, = _recover(tmp_path)["rows"]
    assert result["rank"] == 6 and result["outcome"] == "target"
    assert result["breadth"] is not None
    assert not result["promotion_eligible"]


def test_auxiliary_observer_does_not_accept_real_account_credentials(tmp_path):
    with pytest.raises(ValueError):
        ac.ShadowCapture(tmp_path, WebullSessionConfig("test", "test", sandbox_mode=False, live_mode=True))
