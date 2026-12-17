"""Small, predeclared signal blends shared by live selection and historical replay."""

from math import isfinite
from typing import Any

SELECTION_POLICY_RULES = "joint-signal-blends-v2"
PROFILE_NAMES = ("baseline", "volume_flow", "continuation_news")
RANK_WEIGHTS = ((0.40, 0.30, 0.20, 0.10), (0.50, 0.20, 0.20, 0.10), (0.30, 0.40, 0.20, 0.10))
CONFIRM_WEIGHTS = ((0.45, 0.20, 0.20, 0.15, 0.25), (0.55, 0.10, 0.15, 0.15, 0.35),
                   (0.30, 0.10, 0.35, 0.25, 0.25))


def blend_confirmation(values: tuple[float | None, ...], profile: int = 0) -> float:
    if len(values) != 5:
        raise ValueError("confirmation requires five signal components")
    present = [(value, weight) for value, weight in zip(values, CONFIRM_WEIGHTS[profile]) if value is not None]
    if any(not isfinite(value) or not 0 <= value <= 1 for value, _ in present):
        raise ValueError("confirmation components must be finite scores from zero to one")
    return round(sum(value * weight for value, weight in present) / sum(weight for _, weight in present), 4) if present else 0.5


def replay_confirmation(record: dict[str, Any], direction: str, profile: int, *,
                        min_score: float | None = None) -> dict[str, Any]:
    """Reweight only observed components; never infer a missing historical threshold."""
    unchanged = profile == record.get("signal_profile", 0)
    if direction == "bearish" and "analyst_sell_ratio" not in record and (
            "signal_profile" in record or record.get("analyst_buy_ratio") is not None):
        # Older blends classified every non-buy as a sell, even a unanimous hold.
        raise ValueError("recording lacks explicit bearish analyst components")
    if unchanged and min_score is None:
        return record
    score = record["score"]
    if not unchanged:
        short = direction == "bearish"
        analyst_field = "analyst_sell_ratio" if short else "analyst_buy_ratio"
        required = ("large_flow_ratio", analyst_field, "news_score", "pattern_score",
                    "orderflow_score", "threshold", "signal_profile")
        if any(key not in record for key in required):
            raise ValueError("recording lacks confirmation components or the original decision threshold")
        for key in required[:5]:
            value = record[key]
            if value is not None and (type(value) not in (float, int) or not isfinite(value) or not 0 <= value <= 1):
                raise ValueError("invalid recorded confirmation component")
        flow = record["large_flow_ratio"]
        rating = record[analyst_field]
        ratios = (0.5 if flow is None else round(1 - flow if short else flow, 4),
                  0.5 if rating is None else round(rating, 4))
        score = blend_confirmation((*ratios, record["news_score"], record["pattern_score"], record["orderflow_score"]), profile)
    threshold = record.get("threshold")
    if not isinstance(threshold, (float, int)) or isinstance(threshold, bool) or not isfinite(threshold):
        raise ValueError("invalid recorded confirmation threshold")
    if min_score is not None:
        base = record.get("base_threshold")
        if not isinstance(base, (float, int)) or isinstance(base, bool) or not isfinite(base):
            raise ValueError("recording lacks the original base confirmation threshold")
        threshold = round(min_score + threshold - base, 4)
    return {**record, "score": score, "passed": score >= threshold, "threshold": threshold, "signal_profile": profile,
            **({"base_threshold": min_score} if min_score is not None else {})}
