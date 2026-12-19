"""Outcomes used only after selecting opening candidates. No order or promotion authority."""
from __future__ import annotations

from collections import Counter
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR


def first_move(path: dict, opening: float, config) -> tuple[str, int | None, int | None]:
    """Direction of the first 30% move from the open, even if an earlier stop would have fired.

    Use the same adverse tick rounding as reach_study. A double touch in one
    five-minute bar is an unresolved direction and never earns a successful forecast.
    """
    def level(short):
        raw = Decimal(str(opening)) * (1 + (-1 if short else 1) * Decimal(str(config.target_pct)))
        return float(raw.quantize(Decimal(".01" if raw >= 1 else ".0001"),
                                  rounding=ROUND_FLOOR if short else ROUND_CEILING))

    up, down = level(False), level(True)
    first_up = first_down = None
    for index, (_, high, low, _, _) in enumerate(path.values()):
        if first_up is None and high >= up:
            first_up = index * 5
        if first_down is None and low <= down:
            first_down = index * 5
        if first_up is not None and first_down is not None:
            break
    if first_up == first_down:
        direction = "none" if first_up is None else "ambiguous"
    elif first_down is None or first_up is not None and first_up < first_down:
        direction = "long"
    else:
        direction = "short"
    return direction, first_up, first_down


def observe(stats: Counter, side: str, outcome: str, minute: int | None, reason: str, readings: dict,
            after_sighting: bool) -> None:
    """Disjoint label groups. Use only measured inputs, retaining denominators per field."""
    for cohort in (("archive", "known") if after_sighting else ("archive",)):
        base = f"{cohort}/{side}/"
        if outcome == "target":
            label = "passed" if reason == "passed_range_and_direction" else "missed"
            stats[base + "target/" + reason] += 1
            bucket = "before_15m" if minute < 15 else "15_to_30m" if minute < 30 else (
                "30_to_60m" if minute < 60 else "after_60m")
            stats[base + label + "/timing/" + bucket] += 1
        elif outcome == "ambiguous_stop":
            label = "same_bar_ambiguous"
        else:
            # Separate stocks that crossed the target only after a stop from those that never crossed.
            label = "stopped_before_target" if minute is not None else "nonrunner"
        prefix = base + label + "/"
        stats[prefix + "count"] += 1
        for name, field in (("accelerating_volume", "volume_share"), ("rising_turnover", "turnover_share"),
                            ("compressed_range", "range_share"), ("above_matched_volume", "matched_interval_volume_ratio"),
                            ("rejection_wick", "upper_wick_15m" if side == "long" else "lower_wick_15m"),
                            ("favorable_market_strength", "relative_strength")):
            if field not in readings:
                continue
            value = readings[field]
            if name == "compressed_range":
                positive = value < .5
            elif name == "above_matched_volume":
                positive = value > 1
            elif name == "favorable_market_strength":
                positive = value > 0 if side == "long" else value < 0
            else:
                positive = value > .5
            stats[prefix + name + "/observed"] += 1
            stats[prefix + name + "/positive"] += int(positive)


def summarize(stats: Counter) -> dict:
    def group(cohort, side):
        prefix = f"{cohort}/{side}/"
        result = {"reasons": {k.split("/")[-1]: v for k, v in stats.items()
                              if k.startswith(prefix + "target/")}}
        for label in ("missed", "passed", "nonrunner", "stopped_before_target", "same_bar_ambiguous"):
            key = prefix + label + "/"
            count = stats[key + "count"]
            item = {"count": count, "features": {}}
            if label in ("missed", "passed"):
                item["first_target_window"] = {k.split("/")[-1]: v for k, v in stats.items()
                                               if k.startswith(key + "timing/")}
            for field in ("accelerating_volume", "rising_turnover", "compressed_range", "above_matched_volume",
                          "rejection_wick", "favorable_market_strength"):
                n, hits = (stats[key + field + "/" + part] for part in ("observed", "positive"))
                item["features"][field] = dict(measured=n, missing=count - n, hits=hits, rate=hits/n if n else None)
            result[label] = item
        return result
    return dict(promotion_eligible=False,
                method="All in-band opens with complete paths, counted by symbol-day. A miss is a target before "
                       "a stop excluded by the pre-bell range and direction proxy. No claim an order was possible. "
                "Nonrunners never touched that side's target. Stops before later targets and unknown same-bar "
                "ordering are separate. Same-bar ties are still losses in conservative bracket scoring. "
                       "Timing buckets use bar starts. Volume, dollar turnover and range compare the last two "
                       "complete 15-minute windows. A rejection wick exceeds half the sum of bar ranges. "
                       "Field rates exclude unknowns. No outcome entered the ranking.",
                **{cohort: {side: group(cohort, side) for side in ("long", "short")} for cohort in ("archive", "known")})


def _label(row, side, stage):
    if getattr(row, side) == "unmeasured" or row.move is None:
        return None
    if stage == "movement":
        return row.move != "none"
    if row.move in ("none", "ambiguous"):
        return None
    if stage == "direction":
        return row.move == side
    if row.move == side:
        return getattr(row, side) == "target"
    return None


def stage_counts(rows, side):
    """Visible even before enough distinct observations exist to issue a forecast."""
    result = {"ambiguous_direction_days": sum(r.move == "ambiguous" for r in rows)}
    for stage in ("movement", "direction", "survival"):
        labels = {r.day: y for r in rows if (y := _label(r, side, stage)) is not None}
        result[stage] = dict(measured=len(labels), hits=sum(labels.values()))
    return result


def forecasts(train: list, test: list, side: str, min_days: int, min_symbols: int) -> dict:
    """Freeze three conditional estimates on the training block. Never fit to the evaluation period."""
    stages = {}
    for stage in ("movement", "direction", "survival"):
        known = {r.day: (r.symbol, y) for r in train if (y := _label(r, side, stage)) is not None}
        n = len(known)
        symbols = len({symbol for symbol, _ in known.values()})
        estimate = None
        if n >= min_days and symbols >= min_symbols:
            estimate = (1 + sum(y for _, y in known.values())) / (2 + n)
        held = {r.day: y for r in test if (y := _label(r, side, stage)) is not None}
        stages[stage] = dict(training_days=n, training_symbols=symbols, predicted_rate=estimate,
                             measured=len(held), hits=sum(held.values()),
                             observed_rate=sum(held.values()) / len(held) if held else None,
                             brier=(sum((estimate-y)**2 for y in held.values()) / len(held)
                                    if held and estimate is not None else None))
    stages["ambiguous_direction_days"] = sum(r.move == "ambiguous" for r in test)
    return stages


def calibration(periods: list) -> dict:
    """A new estimate is allowed only at a period boundary. Pool by measured session, never by ticker."""
    results = {}
    for stage in ("movement", "direction", "survival"):
        rows = [fold["stages"][stage] for fold in periods]
        scored = [row for row in rows if row["brier"] is not None]
        n = sum(row["measured"] for row in scored)
        results[stage] = dict(predictions=n, withheld=sum(row["measured"] for row in rows) - n,
                              predicted=sum(row["predicted_rate"] * row["measured"] for row in scored)/n if n else None,
                              observed=sum(row["hits"] for row in scored)/n if n else None,
                              brier=sum(row["brier"] * row["measured"] for row in scored)/n if n else None)
    return results
