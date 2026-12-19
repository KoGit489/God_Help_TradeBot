"""Read-only capture journal checks shared by the compactor and shadow studies."""
from __future__ import annotations

from datetime import date
from pathlib import Path


def gap_path(data, day):
    return Path(data) / "shadow" / "health" / f"{date.fromisoformat(str(day))}.jsonl"


def impaired(data, day):
    """Any journal, even a partial one, means at least one observation may be missing.

    Recovery restores future capture but cannot reconstruct a missing interval.
    """
    path = gap_path(data, day)
    return path.exists() or path.is_symlink() or path.parent.is_symlink() or path.parent.parent.is_symlink()
