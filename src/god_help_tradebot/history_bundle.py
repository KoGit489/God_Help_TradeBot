"""Check and optionally install a local, operator-verified execution history bundle."""

import argparse
import hashlib
import json
import shutil
from bisect import bisect_left
from datetime import date, datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from .execution_evidence import Row, source_time
from .historical_inputs import finite_number, valid_symbol
from .schedule import EASTERN

BYTE_LIMIT = 128_000_000


def local_file(directory: Path, name: str) -> Path:
    if not isinstance(name, str) or not name or Path(name).is_absolute() or ".." in Path(name).parts:
        raise ValueError("history file must be dataset-local")
    path = (directory / name).resolve()
    if directory.resolve() not in path.parents or path.suffix not in (".json", ".jsonl") or not path.is_file():
        raise ValueError("history file must be an existing dataset-local JSON/JSONL file")
    return path


def members(directory: Path, manifest: Row) -> tuple[list[Path], dict[str, Path]]:
    files = manifest.get("files", [])
    if not isinstance(files, list):
        raise ValueError("manifest.files must list the timeline partitions")
    timeline = [local_file(directory, name) for name in files]
    sidecars = {key: local_file(directory, manifest[key]) for key in ("universe_file", "corporate_actions_file") if key in manifest}
    all_paths = timeline + list(sidecars.values())
    if len(set(all_paths)) != len(all_paths) or (directory / "manifest.json").resolve() in all_paths:
        raise ValueError("bundle members must be distinct from each other and the manifest")
    if sum(path.stat().st_size for path in all_paths) > BYTE_LIMIT:
        raise ValueError("dataset exceeds bounded replay memory budget; partition it before research")
    return timeline, sidecars


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iso_day(value: Any) -> date:
    if not isinstance(value, str):
        raise ValueError("expected ISO date")
    return date.fromisoformat(value)


def check_provenance(manifest: Row, directory: Path, paths: list[Path], sidecars: dict[str, Path],
                     steps: list[Row], now: datetime, reasons: list[str]) -> tuple[dict[str, tuple[date, date | None, datetime]], dict[str, str]]:
    hashes = {path.relative_to(directory.resolve()).as_posix(): sha256(path)
              for path in paths + list(sidecars.values())}
    if not hashes or hashes != manifest.get("sha256"):
        reasons.append("missing or mismatched SHA-256 provenance for timeline or reference files")
    stamps = [datetime.fromisoformat(s["time"]) for s in steps]
    members_by_symbol = {}
    actions = {}
    for key in ("universe_file", "corporate_actions_file"):
        if key not in sidecars:
            reasons.append(f"missing verified reference file: {key}")
            continue
        doc = json.loads(sidecars[key].read_text(encoding="utf-8"))
        try:
            retrieved = source_time(doc.get("retrieved_at"))
            start, end = iso_day(doc.get("coverage_start")), iso_day(doc.get("coverage_end"))
            if (not all(isinstance(doc.get(k), str) and doc[k].strip() for k in ("source", "source_ref")) or retrieved is None
                    or retrieved > now or end > retrieved.astimezone(EASTERN).date() or start > end
                    or doc.get("complete") is not True or not isinstance(doc.get("records"), list)
                    or (stamps and (start > stamps[0].astimezone(EASTERN).date() or end < stamps[-1].astimezone(EASTERN).date()))):
                raise ValueError("require named source, source_ref, retrieval time and complete coverage of replay dates")
            if key == "universe_file" and (doc.get("point_in_time") is not True or doc.get("includes_delisted") is not True):
                raise ValueError("require verified point-in-time universe including delistings")
            for row in doc["records"]:
                symbol = row["symbol"]
                known = source_time(row.get("available_at"))
                if not valid_symbol(symbol) or known is None or known > retrieved:
                    raise ValueError("invalid symbol or availability time")
                if key == "universe_file":
                    listed = iso_day(row["listed_at"])
                    delisted = iso_day(row["delisted_at"]) if row.get("delisted_at") is not None else None
                    if symbol in members_by_symbol or (delisted and delisted < listed):
                        raise ValueError("ambiguous listing interval")
                    members_by_symbol[symbol] = (listed, delisted, known)
                else:
                    kind = row["type"]
                    effective = source_time(row.get("effective_at"))
                    field = {"dividend": "amount", "split": "ratio"}.get(kind)
                    value = finite_number(row.get(field)) if field else None
                    if (not field or value is None or value <= 0 or effective is None or known > effective
                            or effective > retrieved or (symbol, kind, effective) in actions):
                        raise ValueError("unsupported, duplicate or unverified corporate action")
                    actions[symbol, kind, effective] = {"symbol": symbol, "type": kind, field: row[field]}
        except (TypeError, ValueError, KeyError, AttributeError) as error:
            reasons.append(f"invalid {key}: {error}")
    expected = [[] for _ in steps]
    for (symbol, _, effective), action in sorted(actions.items(), key=lambda pair: pair[0][2]):
        if symbol not in members_by_symbol:
            reasons.append("corporate action absent from verified universe")
        if stamps and stamps[0] <= effective <= stamps[-1]:
            expected[bisect_left(stamps, effective)].append(action)
    for step, verified in zip(steps, expected):
        if any(action not in verified for action in step["corporate_actions"]):
            reasons.append("timeline corporate action not matched by verified effective event")
        step["corporate_actions"] = verified
    return members_by_symbol, hashes


def import_bundle(source: Path, root: Path, *, install: bool, now: datetime) -> Row:
    from .config import BotConfig, regular_session_strategy
    from .research import audit_dataset, read_json

    manifest_path = local_file(source, "manifest.json")
    manifest = read_json(manifest_path)
    paths, sidecars = members(source, manifest)
    config = regular_session_strategy(BotConfig())
    if not install:
        return audit_dataset(source, now, config, webull=root / "webull")[0]
    if root.resolve() == Path.cwd().resolve() or any((root / f).exists() for f in ("bot_state.json", "equity_performance.json")):
        raise ValueError("bundle installation requires an isolated research root, not the account execution directory")
    destination = root / "history"
    if destination.exists():
        raise ValueError("refusing to replace existing history; use a fresh isolated research root")
    root.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="import-", dir=root) as staging:
        staged = Path(staging) / "history"
        staged.mkdir()
        for path in [manifest_path, *paths, *sidecars.values()]:
            target = staged / path.relative_to(source.resolve())
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
        report, _ = audit_dataset(staged, now, config, webull=root / "webull")
        if report["ready"]:
            staged.rename(destination)
        return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="local directory containing manifest.json and its files")
    parser.add_argument("--root", type=Path, default=Path("research"), help="isolated research root for input overlays")
    parser.add_argument("--install", action="store_true", help="install only a passing bundle, never overwrite existing history")
    parser.add_argument("--hashes", action="store_true", help="print member hashes for comparison with trusted local originals; does not attest provenance")
    args = parser.parse_args()
    if args.hashes:
        if args.install:
            parser.error("use --hashes separately from --install")
        paths, refs = members(args.source, json.loads(local_file(args.source, "manifest.json").read_text(encoding="utf-8")))
        print(json.dumps({p.relative_to(args.source.resolve()).as_posix(): sha256(p) for p in paths + list(refs.values())}, indent=2))
        return
    try:
        report = import_bundle(args.source, args.root, install=args.install, now=datetime.now(timezone.utc))
    except (ValueError, KeyError, TypeError, OSError) as error:
        report = {"ready": False, "error": type(error).__name__, "reasons": [str(error)]}
    print(json.dumps(report, indent=2, allow_nan=False))
    if not report["ready"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
