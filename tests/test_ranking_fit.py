"""Synthetic prospective fixtures, including explicit sidecar clocks and corrupted locks."""
from datetime import date
import json
import os

import pytest
import recorded_days as rd
from test_finalists import NOW, FIRST, SECOND, THIRD, at, rows

from god_help_tradebot import finalists, ranking_fit as models
from god_help_tradebot.backtest import _snapshot_from
from god_help_tradebot.locked_validation import _load
from god_help_tradebot.ranking_runtime import main_inputs


def publish(root, data, now, observed, impaired=None):
    output = finalists.audit(root, now, {}, observed, impaired or {})
    summary = dict(promotion_eligible=False, finalist_research=output, ranking_inputs=models.capture(root, data, output))
    (root/"shadow"/"summary.json").write_text(json.dumps(summary))
    return summary


def series(root, data, tier, *, days=FIRST, impair=(), transform=None):
    publish(root, data, NOW, {})
    samples = rows(days) + rows(days, "short")
    if tier == "main":
        for day in days:
            dt = date.fromisoformat(day)
            t = rd.at(dt, "09:30:00").isoformat()
            candidates = []
            for row in samples:
                if row["day"] != day:
                    continue
                row["time"] = rd.at(dt, "09:30:15").isoformat()
                row["symbol"] += row["side"][0].upper()
                snap = rd.snapshot_row(row["symbol"], 10., 100000, dt)
                candidates.append(dict(symbol=row["symbol"], rank=len(candidates)+1,
                                       snapshot=snap, main=True, side=row["side"], time=t, observed_at=t,
                                       promotion_eligible=False, reach_ready=True, delayed=False))
            rd.write_lines(data / "shadow", dt, candidates)
    if transform:
        samples = transform(samples)
    result = publish(root, data, at(days[-1]), {tier: samples}, {tier: set(impair)})
    assert result["finalist_research"]["status"] == "collecting"
    return result, samples


def test_freeze_uses_only_prior_complete_blocks_and_matches_offline_proof(tmp_path):
    data = tmp_path / "data"
    _, samples = series(tmp_path, data, "fallback")
    assert not models.freeze(tmp_path, "fallback", FIRST[-1])
    text = models.freeze(tmp_path, "fallback", SECOND[0])
    assert models.freeze(tmp_path, "fallback", SECOND[0]) == text
    for arm in (3, 5, 6):
        assert models.valid_model(text, "fallback", arm)
        assert models.bound(tmp_path, text, "fallback", SECOND[0], arm)
    assert not models.bound(tmp_path, text, "fallback", FIRST[-1], 3)
    assert not models.valid_model(text, "main", 3)
    assert not models.valid_model(text, "fallback", 4)
    assert json.loads(text)["through"] == FIRST[-1]
    assert json.loads(text)["table"] == models.fit(samples, "fallback")
    # Later dates cannot affect the model or its binding to the original cutoff.
    publish(tmp_path, data, at(SECOND[-1]), {"fallback": samples + rows(SECOND)})
    assert models.freeze(tmp_path, "fallback", SECOND[0]) == text
    assert models.bound(tmp_path, text, "fallback", SECOND[0], 3)
    assert not models.bound(tmp_path, text, "fallback", THIRD[0], 3)
    assert json.loads(models.freeze(tmp_path, "fallback", THIRD[0]))["through"] == SECOND[-1]


def test_sidecar_nominations_replace_fifteen_second_inputs_and_detect_revisions(tmp_path):
    data = tmp_path / "data"
    result, samples = series(tmp_path, data, "main")
    assert result["ranking_inputs"]["status"] == "collecting"
    text = models.freeze(tmp_path, "main", SECOND[0])
    assert models.bound(tmp_path, text, "main", SECOND[0], 6)
    mapped = []
    for row in samples:
        day = date.fromisoformat(row["day"])
        snap = _snapshot_from(rd.snapshot_row(row["symbol"], 10., 100000, day), when=rd.at(day, "09:30:00"))
        mapped.append({**row, **main_inputs(snap, row["side"])})
    table = json.loads(text)["table"]
    assert table == models.fit(mapped, "main") and table != models.fit(samples, "main")
    path = data / "shadow" / (FIRST[0] + ".jsonl")
    records = [json.loads(x) for x in path.read_text().splitlines()]
    records[0]["snapshot"]["day_high"] = 120
    rd.write_lines(path.parent, date.fromisoformat(FIRST[0]), records)
    result = publish(tmp_path, data, at(FIRST[-1]), {"main": samples})
    assert result["ranking_inputs"]["status"] == "source_changed"
    assert not models.freeze(tmp_path, "main", SECOND[0])
    assert not models.bound(tmp_path, text, "main", SECOND[0], 3)


def test_restored_sidecars_resume_beyond_capture_budget_without_rewriting_inputs(tmp_path):
    data = tmp_path / "data"
    days = FIRST + SECOND + THIRD[:1]
    initial, samples = series(tmp_path, data, "main", days=days)
    assert initial["ranking_inputs"]["status"] == "processing"

    def refresh():
        return publish(tmp_path, data, at(days[-1]), {"main": samples})["ranking_inputs"]

    ready = refresh()
    original = models.freeze(tmp_path, "main", THIRD[0])
    assert original and ready["status"] == "collecting"
    locks = {p: p.read_bytes() for p in (tmp_path / "shadow" / "inputs").glob("*/*.json")}
    assert len(locks) == 41
    for p in (data / "shadow").glob("*.jsonl"):
        stat = p.stat()
        os.utime(p, ns=(stat.st_atime_ns, stat.st_mtime_ns - 10**10))

    # A single pass can only reopen 40 recordings. Dates already rechecked
    # must not repeatedly consume the next pass's budget.
    assert refresh()["status"] == "processing"
    assert refresh() == ready
    assert models.freeze(tmp_path, "main", THIRD[0]) == original
    assert all(p.read_bytes() == raw for p, raw in locks.items())

    path = data / "shadow" / (days[0] + ".jsonl")
    records = [json.loads(x) for x in path.read_text().splitlines()]
    records[0]["snapshot"]["day_high"] = 120
    rd.write_lines(path.parent, date.fromisoformat(days[0]), records)
    assert refresh()["status"] == "source_changed"
    assert not models.bound(tmp_path, original, "main", THIRD[0], 3)


def test_unmeasured_impaired_concentrated_and_post_entry_dates_do_not_train(tmp_path):
    data = tmp_path / "data"
    def transform(samples):
        samples[0].update(outcome="unmeasured", net_return=None, gave_back=None)
        return samples + rows(FIRST, "post_long") + rows(FIRST, "joint")

    series(tmp_path, data, "fallback", transform=transform)
    assert not models.freeze(tmp_path, "fallback", SECOND[0])
    series(tmp_path / "impaired", data, "fallback", impair=[FIRST[1]])
    assert not models.freeze(tmp_path / "impaired", "fallback", SECOND[0])
    series(tmp_path / "one_name", data, "fallback",
           transform=lambda rs: [dict(r, symbol="SAME") if r["rank"] == 1 else r for r in rs])
    assert not models.freeze(tmp_path / "one_name", "fallback", SECOND[0])


def test_source_drift_and_invalid_checksum_block_new_adoption(tmp_path):
    data = tmp_path / "data"
    _, samples = series(tmp_path, data, "fallback")
    text = models.freeze(tmp_path, "fallback", SECOND[0])
    assert models.bound(tmp_path, text, "fallback", SECOND[0], 3)
    samples[0]["net_return"] = -.03
    publish(tmp_path, data, at(FIRST[-1]), {"fallback": samples})
    assert not models.freeze(tmp_path, "fallback", SECOND[0])
    assert not models.bound(tmp_path, text, "fallback", SECOND[0], 3)
    samples[0]["net_return"] = -.022
    publish(tmp_path, data, at(FIRST[-1]), {"fallback": samples})
    lock = next((tmp_path / "shadow" / "finalists").glob("*/fallback/" + FIRST[0] + ".json"))
    old = _load(lock)
    lock.write_text(json.dumps({"content": old, "checksum": "broken"}))
    assert not models.freeze(tmp_path, "fallback", SECOND[0])


def test_canonical_checksum_and_semantic_bounds_cannot_create_worker_artifact(tmp_path):
    series(tmp_path, tmp_path / "data", "fallback")
    text = models.freeze(tmp_path, "fallback", SECOND[0])
    assert text and not models.valid_model(text + " ")
    model = json.loads(text)
    model["table"]["long"]["cells"]["0"]["target"] += .01
    assert not models.valid_model(models._canonical(model))
    def updated():
        model.pop("checksum", None)
        return models._canonical(dict(model, checksum=models._digest(model)))
    assert models.valid_model(updated())
    assert not models.bound(tmp_path, updated(), "fallback", SECOND[0], 3)
    model["table"]["long"]["cells"]["0"]["target"] = True
    assert not models.valid_model(updated())
    model["table"]["long"]["cells"]["0"]["target"] = .99999
    assert not models.valid_model(updated())


@pytest.mark.parametrize("bad", [None, False, 0, "", "{}", "[1]", "inf", "[]", "x"*32769])
def test_malformed_models_are_never_eligible(bad):
    assert not models.valid_model(bad)
