"""Run only a staged, credential-free source copy as an isolated systemd user."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import uuid
import fcntl

SMOKE = ["tests/test_execution_guard.py", "tests/test_maintenance_tracking.py", "tests/test_paper_watch.py",
         "tests/test_order_audit.py", "tests/test_exit_audit.py", "tests/test_ops_audit.py",
         "tests/test_calendar_audit.py", "tests/test_session_integration.py", "tests/test_supervisor.py",
         "tests/test_signal_features.py", "tests/test_signal_model.py", "tests/test_signal_fit.py",
         "tests/test_adaptive_model.py", "tests/test_adaptive_history.py", "tests/test_adaptive_coverage.py",
         "tests/test_adaptive_learning.py",
         "tests/test_research_quality.py", "tests/test_capture_audit.py", "tests/test_opening_archive.py",
         "tests/test_history_recovery.py", "tests/test_history_backfill.py",
         "tests/test_rolling_reviews.py", "tests/test_candidate_quality.py", "tests/test_selection_review.py",
         "tests/test_bracket_research.py", "tests/test_recorded_integrity.py", "tests/test_cohort_audit.py"]


def run(mode):
    src = Path(__file__).resolve().parents[1]
    release = src.name
    if not re.fullmatch("[a-f0-9]{40}", release) or mode not in ("preopen", "full"):
        raise ValueError("unstaged release or unknown test type")
    state = Path("/var/lib/tradebot-checks") / release
    state.mkdir(exist_ok=True, mode=0o755)
    if state.is_symlink():
        raise ValueError("invalid results path")
    # Only sanitized reports and input digests must be readable by the capability-free
    # observer. StateDirectory itself remains behind systemd's private parent.
    state.chmod(0o755)
    sys.path.insert(0, str(src / "src"))
    from god_help_tradebot.release_health import runtime, inputs
    from god_help_tradebot.maintenance_io import save
    lock = (state / (mode + ".lock")).open("a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    result = {"mode": mode, "release": release, "passed": False, "count": 0,
              "attempt": uuid.uuid4().hex, "environment": runtime(), "inputs": inputs(src)}
    result["modules"] = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                         for p in (src / "src" / "god_help_tradebot").glob("*.py")}
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "tests.xml"
        env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin",
               "HOME": tmp, "TMPDIR": tmp, "PYTHONPATH": str(src / "src"), "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        try:
            paths = [str(src / name) for name in (SMOKE if mode == "preopen" else ["tests"])]
            child = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                    "--tb=short", "--junitxml", str(report), *paths],
                                   cwd=tmp, env=env, stdin=subprocess.DEVNULL, timeout=1200)
            suites = ET.parse(report).getroot().findall("testsuite")
            count = sum(int(s.attrib["tests"]) for s in suites)
            cases = sorted((c.get("classname"), c.get("name")) for s in suites for c in s.findall("testcase"))
            result["cases"] = hashlib.sha256(json.dumps(cases).encode()).hexdigest()
            failed = sum(int(s.attrib[key]) for key in ("skipped", "errors", "failures") for s in suites)
            result["failed_cases"] = [case.get("name", "")[:135] for suite in suites
                                      for case in suite.findall("testcase")
                                      if any(item.tag in ("error", "failure", "skipped") for item in case)][:30]
            result.update(count=count, failed=failed,
                          passed=child.returncode == failed == 0 and len(cases) == count
                          and count >= (2278 if mode == "full" else 133))
        finally:
            result["at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            baseline = state / ("baseline-" + mode + ".json")
            if result["passed"]:
                if not baseline.exists():
                    save(baseline, result, durable=True)
                    baseline.chmod(0o644)
                else:
                    previous = json.loads(baseline.read_text())
                    result["passed"] = all(previous.get(k) == result[k] for k in (
                        "inputs", "cases", "count", "modules", "environment", "release", "mode"))
            save(state / (result["attempt"] + ".json"), result, durable=True)
            save(state / (mode + ".json"), result, durable=True)
            (state / (mode + ".json")).chmod(0o644)
            print("isolated release checks", json.dumps({k:v for k,v in result.items() if k not in ("modules","environment")}))
            lock.close()
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1]))
