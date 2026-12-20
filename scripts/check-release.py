"""Run only a staged, credential-free source copy as an isolated systemd user."""
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

SMOKE = ["tests/test_order_audit.py", "tests/test_exit_audit.py", "tests/test_ops_audit.py",
         "tests/test_calendar_audit.py", "tests/test_session_integration.py", "tests/test_supervisor.py"]


def run(mode):
    src = Path(__file__).resolve().parents[1]
    release = src.name
    if not re.fullmatch("[a-f0-9]{40}", release) or mode not in ("preopen", "full"):
        raise ValueError("unstaged release or unknown test type")
    state = Path("/var/lib/tradebot-checks")
    result = {"mode": mode, "release": release, "passed": False, "count": 0}
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp) / "tests.xml"
        env = {"PATH": str(Path(sys.executable).parent) + os.pathsep + "/usr/bin:/bin",
               "HOME": tmp, "TMPDIR": tmp, "PYTHONPATH": str(src / "src"), "LANG": "C.UTF-8",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        try:
            child = subprocess.run([sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                    "--tb=short", "--junitxml", str(report), *(SMOKE if mode == "preopen" else ["tests"])],
                                   cwd=src, env=env, stdin=subprocess.DEVNULL, timeout=1200)
            suites = ET.parse(report).getroot().findall("testsuite")
            count = sum(int(s.attrib["tests"]) for s in suites)
            failed = sum(int(s.attrib[key]) for key in ("skipped", "errors", "failures") for s in suites)
            result.update(count=count, failed=failed,
                          passed=child.returncode == failed == 0 and count >= (2105 if mode == "full" else 20))
        finally:
            result["at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
            temp = state / (mode + ".tmp")
            temp.write_text(json.dumps(result))
            temp.replace(state / (mode + ".json"))
            print("isolated release checks", json.dumps(result))
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1]))
