import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from god_help_tradebot.config import STRATEGY_EPOCH

ROOT = Path(__file__).resolve().parents[1]


def _snippet(marker):
    """The python heredoc of scripts/deploy-vps.sh that contains `marker`, exactly as the script runs it."""
    text = (ROOT / "scripts" / "deploy-vps.sh").read_text(encoding="utf-8")
    (body,) = [block for block in re.findall(r"<<'PY'[^\n]*\n(.*?)\nPY\n", text, flags=re.S) if marker in block]
    return body


def _run(body, tree, cwd, pythonpath=None):
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return subprocess.run([sys.executable, "-", str(tree)], input=body, text=True, capture_output=True,
                          cwd=cwd, env=env, timeout=120)


@pytest.mark.parametrize(("daily", "archive"), [
    ({"strategy": "regular-v1"}, "1"), ({"strategy": STRATEGY_EPOCH}, "0"), (None, "1")])
def test_deploy_epoch_check_reads_the_release_source_without_running_it(tmp_path, daily, archive):
    # config.py imports from its package, so a check that executes the file as a script fails after the service is stopped.
    (tmp_path / "equity_performance.json").write_text(json.dumps({"daily_reviews": daily}), encoding="utf-8")
    result = _run(_snippet("STRATEGY_EPOCH"), ROOT, tmp_path)
    assert (result.returncode, result.stdout.strip()) == (0, archive), result.stderr


def test_deploy_import_check_accepts_the_release_source(tmp_path):
    result = _run(_snippet("iter_modules"), ROOT / "src", tmp_path, pythonpath=ROOT / "src")
    assert result.returncode == 0, result.stderr


def test_deploy_import_check_rejects_a_broken_module_and_a_release_it_did_not_load(tmp_path):
    release = tmp_path / "release"
    package = release / "god_help_tradebot"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "broken.py").write_text("raise RuntimeError('import-time failure')\n", encoding="utf-8")
    body = _snippet("iter_modules")
    broken = _run(body, release, tmp_path, pythonpath=release)
    assert broken.returncode != 0 and "import-time failure" in broken.stderr
    elsewhere = _run(body, tmp_path / "elsewhere", tmp_path, pythonpath=release)
    assert elsewhere.returncode != 0 and "did not load the new release" in elsewhere.stderr
