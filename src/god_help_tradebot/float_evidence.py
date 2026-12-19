"""Point-in-time, optional share counts for opening comparisons. No borrow permissions."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path

from .execution_evidence import entry_report_known, fresh, source_time
from .historical_inputs import valid_symbol

MAX_AGE = 31 * 86400
FIELDS = ("float_shares", "shares_short")
MAX_BYTES = 4 * 1024 * 1024


def fingerprint(path: Path) -> str | None:
    """A corrected share file may have the same size and timestamp as its predecessor."""
    if not path.is_file():
        return None
    if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > MAX_BYTES:
        raise ValueError("unsafe or oversized share data")
    with path.open("rb") as stream:
        return sha256(stream.read(MAX_BYTES + 1)).hexdigest()


class ShareEvidence:
    """Separate measurement, publication and receipt clocks. Never reconstruct float from prices."""

    def __init__(self):
        self.timeline = defaultdict(list)
        self.quality = Counter()
        self.conflicts = set()

    def add(self, row, symbol, receipt):
        if (not isinstance(row, dict) or not isinstance(symbol, str) or row.get("symbol") != symbol
                or not valid_symbol(symbol) or not isinstance(row.get("source"), str)
                or row["source"].strip().lower() in ("", "unknown", "n/a", "inferred", "estimated", "synthetic")
                or not receipt or not row.get("available_at")
                or "received_at" in row and source_time(row["received_at"]) != receipt
                or row.get("delay_minutes", 0) != 0
                or any(row.get(k, False) is not False for k in ("delayed", "promotion_eligible", "estimated"))
                or not entry_report_known(row, receipt, max_age_seconds=MAX_AGE)):
            self.quality["invalid_or_stale"] += 1
            return
        stamp = source_time(row["asof"])
        expires = source_time(row.get("expires_at", stamp + timedelta(seconds=MAX_AGE)))
        fields = [field for field in FIELDS if field in row]
        if (not fields or not expires or expires <= receipt
                or any(type(row[k]) is not int or not int(k == "float_shares") <= row[k] < 10**16 for k in fields)):
            self.quality["invalid_or_stale"] += 1
            return
        for field in fields:
            self.timeline[symbol, field].append((stamp, receipt, expires, row[field]))
        self.quality["accepted_rows"] += 1

    def load(self, path: Path, symbols: set[str], end) -> None:
        """Each dated file contains only that session's input rows. Ignore unsuitable individual rows."""
        if not path.is_file():
            return
        if path.is_symlink() or path.parent.is_symlink() or path.stat().st_size > MAX_BYTES:
            raise ValueError("unsafe or oversized share data")
        with path.open("rb") as stream:
            for i, raw in enumerate(stream):
                if i >= 10000 or len(raw) > 16384:
                    raise ValueError("share data exceeds daily limits")
                try:
                    row = json.loads(raw)
                    symbol = row["symbol"]
                    receipt = source_time(row.get("received_at"))
                    if symbol not in symbols:
                        continue
                    if receipt and receipt >= end:
                        self.quality["after_window"] += 1
                        continue
                    self.add(row, symbol, receipt)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError, OverflowError):
                    self.quality["malformed"] += 1

    def value(self, symbol, name, when):
        """Conflicting values for a vintage suppress it only once both are known."""
        observed = [v for v in self.timeline.get((symbol, name), ()) if v[1] <= when]
        if not observed:
            return None
        latest = max(v[0] for v in observed)
        if not fresh(latest, when, MAX_AGE):
            return None
        rows = [v for v in observed if v[0] == latest]
        values = {v[3] for v in rows}
        if len(values) != 1:
            self.conflicts.add((symbol, name, latest))
            return None
        return next(iter(values)) if all(when < v[2] for v in rows) else None

    def interest(self, symbol, when):
        public = self.value(symbol, "float_shares", when)
        short = self.value(symbol, "shares_short", when)
        return short / public if public and short is not None else None
