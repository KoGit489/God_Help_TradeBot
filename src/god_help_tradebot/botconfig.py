"""Optional bot-config file loading.

Reads guardrail overrides from a JSON file (default `bot_config.json`) so you can
tune risk and screening thresholds without editing code. Missing file or keys
fall back to BotConfig defaults.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from .config import BotConfig

DEFAULT_CONFIG_FILE = Path("bot_config.json")

# Keys in the JSON file that map onto BotConfig fields.
_TUNABLES = {
    "daily_peak_mode": lambda value: value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on"),
    "highest_score_priority": lambda value: value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on"),
    "full_account_allocation": lambda value: value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on"),
    "research_enabled": lambda value: value if isinstance(value, bool) else str(value).strip().lower() in ("1", "true", "yes", "on"),
    "trade_review_enabled": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "account_price_priority": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "min_symbol_price": float,
    "max_symbol_price": float,
    "risk_per_trade_usd": float,
    "reward_multiple": float,
    "max_position_value_usd": float,
    "min_change_percent": float,
    "max_change_percent": float,
    "min_relative_volume": float,
    "min_average_volume": int,
    "max_spread_percent": float,
    "position_pct_of_account": float,
    "allow_shorts": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "stop_pct": float,
    "target_pct": float,
    "min_signals_present": int,
    "require_trend_alignment": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "allow_fallback": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "entry_cooldown_minutes": int,
    "max_trades_per_day": int,
    "require_double_confirmation": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "momentum_max_change_percent": float,
    "entry_limit_spread_fraction": float,
    "entry_chase_polls": int,
    "exit_chase_polls": int,
    "peak_news_weight": float,
    "peak_confirm_polls": int,
    "prepop_fast_trigger": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "paradox_fallback": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "fallback_after_minutes": int,
    "paradox_trend_guard": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
    "screener_list_limit": int,
    "max_confirmations_per_cycle": int,
    "study_interval_days": int,
    "study_target_winning_days": int,
    "study_auto_improve": lambda v: v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on"),
}


def load_bot_config(path: str | Path = DEFAULT_CONFIG_FILE) -> BotConfig:
    """Load BotConfig, applying JSON overrides and BOT_* environment variables."""
    overrides: dict[str, object] = {}
    file_path = Path(path)
    if file_path.exists():
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key, caster in _TUNABLES.items():
                    if key in data:
                        overrides[key] = caster(data[key])
        except (json.JSONDecodeError, OSError, ValueError, TypeError):
            pass  # A malformed file falls back to defaults rather than crashing

    # Environment variables override the file (BOT_MAX_SYMBOL_PRICE=5, etc.).
    for key, caster in _TUNABLES.items():
        env_value = os.environ.get(f"BOT_{key.upper()}")
        if env_value is not None:
            try:
                overrides[key] = caster(env_value)
            except (ValueError, TypeError):
                continue

    if not overrides:
        return BotConfig()
    base = BotConfig()
    values = {field: getattr(base, field) for field in _TUNABLES}
    values.update(overrides)
    return BotConfig(**values)


__all__ = ["load_bot_config", "DEFAULT_CONFIG_FILE"]
