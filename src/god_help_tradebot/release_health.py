"""Audit the release inputs and forecast resource pressure without changing bot settings."""
from datetime import date, timedelta
from hashlib import sha256
from importlib import metadata
from math import isfinite
from pathlib import Path
from statistics import median
import sys

from .maintenance_io import MiB, maybe, save

# Test-only tools have their own environment. Compare all runtime dependencies.
PACKAGES = ("cachetools", "certifi", "cffi", "charset-normalizer", "cryptography", "grpcio",
            "idna", "jmespath", "paho-mqtt", "protobuf", "pycparser", "requests", "six",
            "urllib3", "webull-openapi-python-sdk")


def runtime():
    return {"python": list(sys.version_info[:3]), "platform": sys.platform,
            "dependencies": {name: metadata.version(name) for name in PACKAGES}}


def inputs(base):
    files = [base / "pyproject.toml"]
    for root in ("tests", "scripts", "src/god_help_tradebot"):
        files.extend(p for p in (base / root).rglob("*")
                     if p.suffix in (".py", ".sh", ".ps1") and p.is_file())
    digest = sha256()
    for file in sorted(files):
        if file.is_symlink():
            raise ValueError("linked release file")
        digest.update(file.relative_to(base).as_posix().encode() + b"\0")
        digest.update(sha256(file.read_bytes()).digest())
    return digest.hexdigest()


def verified(result, release_dir, base):
    """Require staged test identity and the same runtime environment on every pass."""
    try:
        expected = maybe(release_dir / ("baseline-" + result["mode"] + ".json"))
        return (expected.get("release") == result["release"] and expected.get("passed") is True
                and result["environment"] == runtime() == expected["environment"]
                and result["inputs"] == inputs(base) == expected["inputs"]
                and result["cases"] == expected["cases"] and result["count"] == expected["count"])
    except (KeyError, TypeError, OSError, ValueError, metadata.PackageNotFoundError):
        return False


def forecast(history, limits):
    """Median pairwise trend over distinct dates. Unknowns must never become zeros."""
    result = {}
    for metric, bound in limits.items():
        observations = [(date.fromisoformat(day), data[metric]) for day, data in sorted(history.items())
                        if type(data.get(metric)) in (int, float) and isfinite(data[metric])]
        if not observations:
            continue
        rates = [(b-a)/(db-da).days for i, (da,a) in enumerate(observations) for db,b in observations[i+1:]]
        slope = median(rates) if len(observations) >= 4 else None
        value = observations[-1][1]
        distance = (bound-value)/slope if slope else None
        approaching = (slope and (slope < 0 if metric == "free_mib" else slope > 0))
        result[metric] = dict(samples=len(observations), current=value, daily_change=slope, threshold=bound,
                              days_to_threshold=round(distance, 1) if approaching and distance >= 0 else None)
    return result


def capacity(base, now, metrics):
    path = base / "maintenance" / "capacity.json"
    prior = maybe(path).get("history", {})
    history = {}
    for i in range(1, 29):
        day = str(now.date()-timedelta(days=i))
        if isinstance(prior, dict) and isinstance(prior.get(day), dict):
            history[day] = prior[day]
    ledger = base / "equity_performance.json"
    work = maybe(base / "research" / "report.json", 16*MiB).get("work")
    spent = work.get("seconds") if isinstance(work, dict) else None
    history[str(now.date())] = dict(free_mib=metrics["free_mib"],
                                    ledger_mib=ledger.stat().st_size / MiB if ledger.is_file() else None,
                                    research_seconds=spent if type(spent) in (float, int) and isfinite(spent) else None,
                                    poll_ms=metrics.get("elapsed_ms") if type(metrics.get("elapsed_ms")) is int else None)
    projection = forecast(history, {"free_mib":4096, "ledger_mib":56, "research_seconds":216, "poll_ms":150000})
    save(path, dict(history=history, projection=projection))
    return projection
