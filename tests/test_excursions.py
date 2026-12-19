from datetime import timedelta
from decimal import Decimal

import pytest

from god_help_tradebot.excursions import CampaignPaths, Excursions, paper_history
from god_help_tradebot.paper import Quote
from test_parallel_sim import at, run, quote


def book(seconds, bid, ask, size=10):
    return Quote("ABC", Decimal(bid), Decimal(ask), Decimal(ask), Decimal(size), Decimal(size), asof=at(seconds))


@pytest.mark.parametrize("short, best, worst", [(True, 10, -30), (False, 20, -20)])
def test_marks_only_usable_side_and_unique_receipts(short, best, worst):
    path = Excursions(at(0), short)
    for received, q in [(1, book(0, 1, 1)), (1, book(1, 12, 13)), (2, book(1, 15, 16)),
                        (2, book(2, 8, 9, 1)), (3, book(4, 18, 19)), (40, book(6, 1, 2))]:
        path.mark(at(received), q, Decimal(10), 10)
    r = path.result(at(41))
    assert (r["samples"], r["full_size_marks"], r["max_gap_seconds"]) == (2, 1, 39)
    assert (r["mfe_pct"], r["mae_pct"]) == (best, worst)


@pytest.mark.parametrize("side, adverse, later", [("long", 8, 14), ("short", 12, 6)])
def test_stop_locks_results_before_later_touch(side, adverse, later):
    r = run([quote(0), quote(2, adverse), quote(3, later)], side=side)
    assert r["exit"] == "stop" and r["net_per_share"] < 0 and r["excursions"]["mfe_pct"] == 0
    assert r["post_stop"]["later_target_touch"] and not r["post_stop"]["session_complete"]
    assert not r["path_gap"]


def test_campaign_as_of_cost_basis_first_exit_and_conflicts(tmp_path):
    paths = CampaignPaths()
    trade = dict(trade_id="hidden", symbol="ABC", direction="long", fallback=True, opened_at=at(0).isoformat(),
                 entry_quantity=10, entry_notional="100", closed_at=at(12).isoformat(), exit_notional="210")
    paths.fill(trade, at(0), entering=True)
    paths.observe(at(2), book(2, 11, 12))
    trade.update(entry_quantity=20, entry_notional="240")
    paths.fill(trade, at(3), entering=True)
    paths.observe(at(4), book(3, 20, 20))
    paths.observe(at(5), book(5, 9, 10))
    paths.fill(trade, at(6), entering=False)
    paths.observe(at(7), book(7, 20, 21))
    paths.finish(trade, tmp_path)
    file, = (tmp_path / "paper_paths").glob("*.jsonl")
    assert "hidden" not in file.read_text()
    assert paper_history(tmp_path, at(11))[0]["sessions"] == 0
    report, records = paper_history(tmp_path, at(15))
    group = report["by_tier"]["fallback_long"]
    assert (group["paths"], group["median_mfe_pct"], group["median_mae_pct"]) == (1, 10, -25)
    assert records[file.stem]["realized_pct"] == -12.5
    with file.open("a") as out:
        out.write(file.read_text().replace("ABC", "XYZ"))
    report, records = paper_history(tmp_path, at(15))
    assert not records and report["invalid"] == [file.stem]


def test_restart_does_not_create_a_complete_path():
    paths = CampaignPaths()
    trade = dict(trade_id="old", symbol="ABC", direction="short", opened_at=at(0).isoformat(),
                 entry_quantity=5, entry_notional="50", closed_at=at(12).isoformat(), exit_notional="40")
    paths.fill(trade, at(5), entering=True)
    paths.observe(at(6), book(6, 8, 9))
    paths.fill(trade, at(7), entering=False)
    paths.finish(trade)
    assert paths.completed[0]["partial"] and paths.completed[0]["realized_pct"] == 20
