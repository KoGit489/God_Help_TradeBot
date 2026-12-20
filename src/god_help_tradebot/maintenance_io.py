"""Small private files shared between the bot and its out-of-process observer."""
from __future__ import annotations

import json
import math
import os
import tempfile
from datetime import datetime
from pathlib import Path

MiB = 1024 ** 2


def read(path: Path, limit: int = 2 * MiB) -> dict:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > limit:
        raise ValueError("unavailable or oversized maintenance input")
    with path.open("rb") as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("oversized maintenance input")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("not an object")
    return data


def maybe(path: Path, limit: int = 2 * MiB) -> dict:
    try:
        return read(path, limit)
    except (ValueError, OSError, RecursionError):
        return {}


def save(path: Path, data: dict, *, durable=False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("unsafe maintenance destination")
    buf = json.dumps(data, separators=(",", ":"), allow_nan=False)
    fd, name = tempfile.mkstemp(prefix=".tmp-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf8") as f:
            f.write(buf)
            if durable:
                f.flush()
                os.fsync(f.fileno())
        os.replace(name, path)
        if durable and os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        Path(name).unlink(missing_ok=True)


def age(stamp, now: datetime) -> float:
    try:
        then = datetime.fromisoformat(stamp)
        if then.tzinfo and now.tzinfo:
            return now.timestamp() - then.timestamp()
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return math.inf


def fresh(stamp, now: datetime, limit: float) -> bool:
    return 0 <= age(stamp, now) <= limit
