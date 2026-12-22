"""Independent, versioned research partitions. Never used by execution or promotion.

A local, explicitly authorized provider file may supply listings (including
expired listings), actions, halts and unadjusted historical M5. Source time,
download time and ingestion are distinct. The legacy study stays untouched.
"""
from __future__ import annotations

from array import array
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import date, datetime, time, timedelta
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
import zlib

from .execution_evidence import source_time
from .historical_inputs import HistoricalInputArchive, valid_symbol
from .history_backfill import MAX_BYTES, MIN_FREE
from .schedule import EASTERN, get_trading_session, replay_calendar
from .selection_signals import INTERVAL, LOOKBACK, SelectionArchive, _unusable

NAME = "history-recovery-v1.sqlite3"
MAX_INPUT = 8 * 1024**2
MAX_INFLATED = 32 * 1024**2
SOURCE = "Webull OpenAPI"
SCHEMA = """
CREATE TABLE IF NOT EXISTS inputs (
    id INTEGER PRIMARY KEY, source TEXT, day TEXT, version TEXT, retrieved TEXT,
    observed INTEGER, body BLOB, checksum TEXT, UNIQUE(source,day,version));
CREATE VIEW IF NOT EXISTS current_inputs AS
    SELECT * FROM inputs WHERE id IN (SELECT max(id) FROM inputs GROUP BY source,day);
CREATE TABLE IF NOT EXISTS chunks (
    day TEXT, version TEXT, seq INTEGER, offset INTEGER, n INTEGER, checksum TEXT, body BLOB,
    PRIMARY KEY(day,version,seq));
CREATE TABLE IF NOT EXISTS progress (
    day TEXT PRIMARY KEY, version TEXT, checksum TEXT, body BLOB);
CREATE TABLE IF NOT EXISTS seen (
    input INTEGER, symbol TEXT, side TEXT, at TEXT, PRIMARY KEY(input,symbol));
CREATE TABLE IF NOT EXISTS probes (
    input INTEGER, symbol TEXT, side TEXT, evidence TEXT, priority INTEGER, path TEXT,
    PRIMARY KEY(input,symbol,side));
CREATE TABLE IF NOT EXISTS cohorts (
    day TEXT PRIMARY KEY, checksum TEXT, body BLOB, through TEXT, cursor INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS jobs (
    symbol TEXT, lo INTEGER, hi INTEGER, priority INTEGER, origin TEXT,
    state TEXT DEFAULT 'pending', tries INTEGER DEFAULT 0, solo INTEGER DEFAULT 0,
    PRIMARY KEY(symbol,lo,hi));
CREATE INDEX IF NOT EXISTS pending ON jobs(state,priority,hi,lo);
CREATE TABLE IF NOT EXISTS gate (id INTEGER PRIMARY KEY, until REAL, status TEXT);
CREATE TABLE IF NOT EXISTS manifests (
    id INTEGER PRIMARY KEY, provider TEXT, version TEXT, checksum TEXT, retrieved TEXT,
    UNIQUE(provider,version));
CREATE TABLE IF NOT EXISTS facts (
    manifest INTEGER, symbol TEXT, kind TEXT, available REAL, checksum TEXT, body BLOB);
CREATE INDEX IF NOT EXISTS by_security ON facts(symbol,kind,available);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY, day TEXT, symbol TEXT, source TEXT, retrieved TEXT,
    identity TEXT, checksum TEXT, body BLOB, n INTEGER, UNIQUE(day,symbol,source,checksum,identity));
CREATE INDEX IF NOT EXISTS dates ON pages(day,symbol);
CREATE INDEX IF NOT EXISTS securities ON pages(symbol,day);
"""


def ticker(symbol):
    return valid_symbol(symbol) and len(symbol) <= 20 and symbol[0].isalpha() and symbol[-1].isalnum()


@contextmanager
def database(webull, *, write=False, create=False):
    path = webull / NAME
    if path.is_symlink() or webull.is_symlink():
        raise ValueError("unsafe recovery path")
    if create:
        webull.mkdir(parents=True, exist_ok=True)
    if not path.exists() and not create:
        yield None
        return
    if write and shutil.disk_usage(webull).free < MIN_FREE:
        raise OSError("insufficient recovery storage")
    mode = "rwc" if create else "rw" if write else "ro"
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True, timeout=.25)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        if write:
            page_size = db.execute("PRAGMA page_size").fetchone()[0]
            db.execute(f"PRAGMA max_page_count={MAX_BYTES // page_size}")
        if create:
            db.executescript(SCHEMA)
        yield db


def pack(value):
    raw = json.dumps(value, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()
    if len(raw) > MAX_INFLATED:
        raise ValueError("oversized history partition")
    return sha256(raw).hexdigest(), zlib.compress(raw, level=2)


def unpack(row):
    decomp = zlib.decompressobj()
    try:
        raw = decomp.decompress(row["body"], MAX_INFLATED + 1)
    except zlib.error as exc:
        raise ValueError("invalid recovery compression") from exc
    if (not decomp.eof or decomp.unused_data or len(raw) > MAX_INFLATED
            or sha256(raw).hexdigest() != row["checksum"]):
        raise ValueError("damaged history partition")
    return json.loads(raw)


def _day(day):
    parsed = date.fromisoformat(str(day))
    if parsed.isoformat() != str(day):
        raise ValueError("use YYYY-MM-DD")
    return parsed


def days(webull, *, include_bars=False):
    with database(webull) as db:
        if db is None:
            return []
        query = "SELECT day FROM current_inputs WHERE source='scan' AND observed>0"
        if include_bars:
            query += " UNION SELECT day FROM pages"
        return [r[0] for r in db.execute(query + " ORDER BY day")]


def symbols(webull, day, *, trailing=False):
    first = (_day(day) - LOOKBACK).isoformat() if trailing else str(day)
    with database(webull) as db:
        return [] if db is None else [r[0] for r in db.execute(
            "SELECT DISTINCT symbol FROM pages WHERE day BETWEEN ? AND ? ORDER BY symbol", (first, str(day)))]


def sightings(webull):
    with database(webull) as db:
        return {} if db is None else dict(db.execute(
            "SELECT symbol,min(substr(at,1,10)) FROM seen JOIN current_inputs ON id=input GROUP BY symbol"))


def stamp(webull, day):
    """Invalidate a changed date and dependent lookback windows, not every cache."""
    first = (_day(day) - LOOKBACK).isoformat()
    ids = []
    for kind in ("corporate_actions", "universe"):
        folder = webull / "inputs" / kind
        for path in sorted(folder.glob("*.json")):
            stat = path.stat()
            ids.append((kind, path.name, stat.st_size, stat.st_mtime_ns))
    with database(webull) as db:
        if db is not None:
            ids.extend(tuple(db.execute(sql, args).fetchone()) for sql, args in (
                ("SELECT max(id) FROM inputs WHERE day<=?", (str(day),)),
                ("SELECT max(id),count(*) FROM pages WHERE day BETWEEN ? AND ?", (first, str(day))),
                ("SELECT max(id) FROM manifests", ())))
    return sha256(repr(ids).encode()).hexdigest()


def _when(value):
    stamp = source_time(value)
    if stamp is None:
        raise ValueError("explicit timestamp with timezone required")
    return stamp.astimezone(EASTERN)


def _text(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 128:
        raise ValueError("invalid historical identity")
    return value


def _finite(x):
    return type(x) in (float, int) and math.isfinite(x)


def save_page(db, symbol, day, rows, source, retrieved, identity=""):
    sess = get_trading_session(_day(day))
    if not sess or not ticker(symbol) or not 0 < len(rows) <= 144 or retrieved < sess.market_close:
        raise ValueError("invalid history page")
    first = sess.market_open.replace(hour=4, minute=0).timestamp()
    last = sess.market_close.timestamp()
    previous = 0
    for r in rows:
        if (not isinstance(r, list) or len(r) != 6 or type(r[0]) is not int or r[0] % 300
                or not first <= r[0] < last or r[0] <= previous
                or not all(_finite(x) for x in r[1:]) or not 0 < r[3] <= r[1] <= r[2]
                or not r[3] <= r[4] <= r[2] or r[5] < 0):
            raise ValueError("invalid unadjusted M5 print")
        previous = r[0]
    checksum, body = pack(dict(symbol=symbol, day=day, source=source, identity=identity, rows=rows))
    db.execute("""INSERT OR IGNORE INTO pages(day,symbol,source,retrieved,identity,checksum,body,n)
                  VALUES(?,?,?,?,?,?,?,?)""",
               (day, symbol, source, retrieved.isoformat(), identity, checksum, body, len(rows)))


@replay_calendar()
def import_provider(webull: Path, path: Path, *, now: datetime, checksum: str) -> dict:
    """Import one explicitly licensed, checksum-pinned batch atomically. No service is contacted."""
    if path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_INPUT:
        raise ValueError("invalid provider file")
    raw = path.read_bytes()
    if sha256(raw).hexdigest() != checksum:
        raise ValueError("unexpected provider file")
    data = json.loads(raw)
    provider, version = _text(data["provider"]), _text(data["version"])
    retrieved = _when(data["retrieved_at"])
    if (retrieved > now or data.get("authorized") is not True or provider == SOURCE or _unusable(data, False)
            or not isinstance(data["records"], list) or not 1 <= len(data["records"]) <= 50000):
        raise ValueError("invalid provider manifest")
    with database(webull, write=True, create=True) as db, db:
        old = db.execute("SELECT checksum FROM manifests WHERE provider=? AND version=?", (provider, version)).fetchone()
        if old is not None:
            if old[0] != checksum:
                raise ValueError("provider version already sealed")
            return dict(status="unchanged", promotion_eligible=False)
        mid = db.execute("INSERT INTO manifests(provider,version,checksum,retrieved) VALUES(?,?,?,?)",
                         (provider, version, checksum, retrieved.isoformat())).lastrowid
        for row in data["records"]:
            kind, symbol = row["kind"], row["symbol"]
            identity, available = _text(row["permanent_id"]), _when(row["available_at"])
            if not ticker(symbol) or available > retrieved or _unusable(row, False):
                raise ValueError("invalid evidence or publication time")
            if kind == "M5":
                if (row.get("adjustment") != "unadjusted" or row.get("sessions") != ["PRE", "RTH"]
                        or (_day(row["day"]) - now.astimezone(EASTERN).date()).days < -5 * 366):
                    raise ValueError("invalid M5 basis or history horizon")
                save_page(db, symbol, row["day"], row["ohlcv"], provider, available, identity)
                continue
            if kind == "listing":
                start = _when(row["listed_at"])
                if row.get("delisted_at") and _when(row["delisted_at"]) <= start:
                    raise ValueError("invalid listing interval")
                if "issuer_id" in row:
                    _text(row["issuer_id"])
                if "event_id" in row:
                    _text(row["event_id"])
            elif kind == "halt":
                start = _when(row["start"])
                if start > available or row.get("end") and _when(row["end"]) <= start:
                    raise ValueError("invalid halt interval")
            elif kind == "action":
                _when(row["effective_at"])
                if row["type"] not in ("split", "dividend", "merger", "rename", "spinoff"):
                    raise ValueError("unknown corporate action")
                if row["type"] == "split" and (not _finite(row.get("ratio")) or not 0 < row["ratio"] <= 1e6):
                    raise ValueError("invalid new shares per old share")
            else:
                raise ValueError("unknown history record type")
            db.execute("INSERT INTO facts VALUES(?,?,?,?,?,?)",
                       (mid, symbol, kind, available.timestamp(), *pack(row)))
    return dict(status="imported", provider=provider, version=version, rows=len(data["records"]),
                promotion_eligible=False)


def _active(rows, when):
    latest = {}
    for item in rows:
        start = _when(item["listed_at"])
        if start > when or _when(item["available_at"]) > when:
            continue
        key = item.get("permanent_id"), start, item.get("provider")
        if key not in latest or _when(item["available_at"]) > _when(latest[key]["available_at"]):
            latest[key] = item
    return [item for item in latest.values() if not item.get("delisted_at") or when < _when(item["delisted_at"])]


def listed(webull, day):
    """Dated constituents known before the day's first bar, independent of subsequent returns."""
    when = datetime.combine(_day(day), time(4), EASTERN)
    groups = defaultdict(list)
    with database(webull) as db:
        if db is not None:
            for row in db.execute("SELECT * FROM facts WHERE kind='listing' AND available<=?", (when.timestamp(),)):
                groups[row["symbol"]].append(unpack(row))
    return sorted(s for s, rows in groups.items() if len({r["permanent_id"] for r in _active(rows, when)}) == 1)


class Archive(SelectionArchive):
    """Merge only agreeing observations. Never average competing providers or bridge a symbol change."""
    def __init__(self, webull, day, check=None):
        super().__init__(webull / "bars", check, supplemental=webull / "forward-bars",
                         backfill=webull / "backfill-bars", tracking=webull / "tracking" / "backfill-bars")
        self.webull = webull
        self.day = _day(day)
        self.cutoff = datetime.combine(self.day, time(4), EASTERN)
        self.limit = self.cutoff.replace(hour=16)
        self.start = self.cutoff - LOOKBACK
        self._info = {}
        self._inputs = HistoricalInputArchive(webull / "inputs")
        self.conflicts = {}
        self._halts = {}
        with database(webull) as db:
            self._known_facts = set() if db is None else {r[0] for r in db.execute("SELECT DISTINCT symbol FROM facts")}
        self._known_pages = set(symbols(webull, day, trailing=True))

    def _facts(self, symbol, kind, when):
        if not ticker(symbol):
            raise ValueError("invalid history symbol")
        if symbol not in self._known_facts:
            return []
        with database(self.webull) as db:
            if db is None:
                return []
            return [dict(unpack(r), provider=r["provider"]) for r in db.execute(
                """SELECT f.body,f.checksum,m.provider FROM facts f JOIN manifests m ON m.id=f.manifest
                   WHERE f.symbol=? AND f.kind=? AND f.available<=? ORDER BY f.available, m.id""",
                (symbol, kind, when.timestamp()))]

    def _policy(self, symbol):
        if symbol in self._info:
            return self._info[symbol]
        listings = self._facts(symbol, "listing", self.cutoff)
        listings.extend(r for r in self._inputs.at(symbol, "universe", self.cutoff)
                        if r.get("explicit_asof") and r.get("listed_at"))
        active = _active(listings, self.cutoff)
        ids = {r["permanent_id"] for r in active if r.get("permanent_id")}
        ok = (not listings or bool(active)) and len(ids) <= 1
        start = max((_when(item["listed_at"]) for item in active), default=self.start)
        identity = next(iter(ids)) if len(ids) == 1 else None
        info = next((r for r in reversed(active) if r.get("permanent_id") == identity), {})
        splits = {}
        actions = self._facts(symbol, "action", self.cutoff)
        actions.extend(r for r in self._inputs.at(symbol, "corporate_actions", self.cutoff)
                       if r.get("explicit_asof"))
        for item in actions:
            at = _when(item["effective_at"])
            if at < max(self.start, start) or at >= self.limit or item["type"] == "dividend":
                continue
            if item.get("permanent_id") and item.get("permanent_id") != identity:
                ok = False
            if item["type"] != "split" or at > self.cutoff:
                ok = False
            else:
                ratio = float(item["ratio"])
                if not math.isfinite(ratio) or ratio <= 0 or splits.setdefault(at, ratio) != ratio:
                    ok = False
        self._info[symbol] = (ok, info, max(start, self.start), splits)
        return self._info[symbol]

    def metadata(self, symbol):
        return dict(self._policy(symbol)[1])

    def identity(self, symbol):
        return self._policy(symbol)[1].get("permanent_id")

    def safe(self, symbol):
        return self._policy(symbol)[0]

    def requires_rebuild(self, symbol):
        ok, info, first, splits = self._policy(symbol)
        return not ok or bool(info or splits) or first > self.start

    def halted(self, symbol, timestamp):
        when = _when(timestamp)
        if symbol not in self._halts:
            self._halts[symbol] = self._facts(symbol, "halt", self.limit)
        rows = [r for r in self._halts[symbol] if _when(r["available_at"]) <= when]
        if not rows:
            return None
        return any(_when(r["start"]) <= when and (not r.get("end") or when < _when(r["end"])) for r in rows)

    def _load(self, symbol):
        if symbol in self.cache:
            if self.check:
                self.check()
            self.cache.move_to_end(symbol)
            return self.cache[symbol]
        ok, info, first, splits = self._policy(symbol)
        if not ok:
            return array("d"), array("d")
        times, values = super()._load(symbol)
        self.cache.pop(symbol)
        self.cache_bytes -= (len(times) + len(values)) * 8
        lo, hi = first.timestamp(), self.limit.timestamp()
        observations = {t: tuple(values[5*i:5*i+5]) for i, t in enumerate(times) if lo <= t < hi}
        conflicts = set()
        if symbol in self._known_pages:
            with database(self.webull) as db:
                if db is None:
                    raise ValueError("lost historical partitions")
                pages = db.execute("SELECT * FROM pages WHERE symbol=? AND day BETWEEN ? AND ? LIMIT 257",
                                   (symbol, first.date().isoformat(), self.day.isoformat())).fetchall()
                if len(pages) > 256:
                    raise ValueError("too many versions of the same security window")
                for row in pages:
                    if self.check:
                        self.check()
                    page = unpack(row)
                    if any(page[k] != row[k] for k in ("source", "day", "symbol", "identity")):
                        raise ValueError("inconsistent historical partition")
                    if row["identity"] and row["identity"] != info.get("permanent_id"):
                        continue
                    for stamp, *values_at in page["rows"]:
                        if lo <= stamp < hi and observations.setdefault(stamp, tuple(values_at)) != tuple(values_at):
                            conflicts.add(stamp)
        self.conflicts[symbol] = len(conflicts)
        times = array("d", sorted(observations.keys() - conflicts))
        values = array("d")
        for t in times:
            vals = observations[t]
            if splits:
                factor = math.prod(v for at, v in splits.items() if t < at.timestamp())
                vals = (*[v / factor for v in vals[:4]], vals[4] * factor)
                if not all(math.isfinite(v) for v in vals):
                    raise ValueError("invalid split adjustment")
            values.extend(vals)
        self.cache[symbol] = (times, values)
        self.cache_bytes += (len(times) + len(values)) * 8
        while self.cache_bytes > 32 * 1024 * 1024 or len(self.cache) > 400:
            _, (old, old_values) = self.cache.popitem(last=False)
            self.cache_bytes -= (len(old) + len(old_values)) * 8
        return times, values


def verify(path):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        if db.execute("PRAGMA integrity_check").fetchall()[0][0] != "ok":
            raise ValueError("damaged history database")
        checked = 0
        for table in ("inputs", "cohorts", "facts", "pages", "chunks", "progress"):
            for row in db.execute(f"SELECT * FROM {table}"):
                data = unpack(row)
                if table == "pages" and any(row[k] != data[k] for k in ("source", "day", "symbol", "identity")):
                    raise ValueError("corrupt historical identity")
                if table == "facts" and (row["kind"] != data["kind"] or row["symbol"] != data["symbol"] or
                        row["available"] != _when(data["available_at"]).timestamp()):
                    raise ValueError("corrupt reference identity")
                if table == "inputs" and row["source"] == "scan" and isinstance(data, dict):
                    actual = [r[0] for r in db.execute("SELECT checksum FROM chunks WHERE day=? AND version=? ORDER BY seq",
                                                       (row["day"], row["version"]))]
                    if actual != data["chunks"]:
                        raise ValueError("missing recorded scan partition")
                checked += 1
    return dict(status="verified", partitions=checked, promotion_eligible=False)


def backup(webull: Path, destination: Path) -> dict:
    """SQLite online copy followed by opening and validating each sealed partition before publication."""
    if destination.is_symlink() or destination.resolve() == (webull / NAME).resolve():
        raise ValueError("invalid history backup path")
    with database(webull) as db:
        if db is None:
            return dict(status="absent", promotion_eligible=False)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if shutil.disk_usage(destination.parent).free < MIN_FREE + (webull / NAME).stat().st_size:
            raise OSError("insufficient backup storage")
        with TemporaryDirectory(dir=destination.parent) as work:
            temp = Path(work) / NAME
            with closing(sqlite3.connect(temp)) as target:
                db.backup(target, pages=128)
            result = verify(temp)
            temp.replace(destination)
            return result
